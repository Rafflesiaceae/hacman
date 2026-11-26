/* Cache cleanup: keeps the cache directory bounded without a timer or daemon.
 *
 * Deleting a large work directory can take minutes, and nobody should wait
 * for that, neither an install that just invalidated its slot nor the program
 * a shim is about to exec. Every deletion therefore happens in two phases:
 *
 *   1. rename(<key>.work, <key>.trash-<random>), instant and atomic. From that
 *      moment the slot is empty and a new install can start right away.
 *   2. Removing the trash tree, in a detached, low-priority worker process.
 *
 * Nothing ever reads from trash, so a worker that is killed halfway leaves a
 * state the next worker simply continues from.
 *
 * The worker is detached as far as a process can be: double fork, so it is
 * not a child of the program hacman execs next (a `wait` there must not wait
 * for it); setsid(), so a terminal's Ctrl-C or timeout(1) killing the
 * caller's process group does not hit it; standard descriptors on /dev/null
 * and every other descriptor closed, so a caller reading hacman's output
 * through a pipe sees EOF as soon as the program it ran exits.
 *
 * Workers serialize on <cache>/gc.lock and report into <cache>/gc.log.
 * HACMAN_GC=0 disables all of it: trash is then removed in the foreground,
 * as before. */

#define _GNU_SOURCE
#include "hacman.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif

#define GC_LOCK_NAME "gc.lock"
#define GC_LOG_NAME  "gc.log"
#define GC_KEY_HEX   16

/* What a worker process does. */
typedef enum {
    GC_MODE_TRASH = 0 /* remove trash only, after waiting for other workers */
} gc_mode;

/* The kinds of slot names the cleanup recognises. Anything else in the cache
 * directory is never touched. */
typedef enum { GC_KEY_P = 0, GC_KEY_C, GC_KEY_URL, GC_KEY_CMD } gc_key_kind;

/* What one directory entry of a slot is. */
typedef enum {
    GC_ENTRY_RECORD = 0, /* <key>                 */
    GC_ENTRY_WORK,       /* <key>.work            */
    GC_ENTRY_LOCK,       /* <key>.lock            */
    GC_ENTRY_TMP,        /* <key>.tmp.<pid>       */
    GC_ENTRY_TRASH       /* <key>.trash-<random>  */
} gc_entry_kind;

/* Where log lines go: gc.log, and in the foreground also stdout. */
static int log_fd = -1;
static int log_stdout;

int hm_gc_enabled(void)
{
    const char *value = hm_env_get()->gc;
    return value == NULL || strcmp(value, "0") != 0;
}

static void gc_log(const char *fmt, ...)
{
    va_list ap;

    if (log_fd >= 0) {
        va_start(ap, fmt);
        vdprintf(log_fd, fmt, ap);
        va_end(ap);
    }
    if (log_stdout) {
        va_start(ap, fmt);
        vdprintf(1, fmt, ap);
        va_end(ap);
    }
}

/* dir + "/" + name into `out`. Returns -1 when it does not fit. */
static int join_path(char *out, size_t cap, const char *dir, const char *name)
{
    int n = snprintf(out, cap, "%s/%s", dir, name);
    return (n < 0 || (size_t)n >= cap) ? -1 : 0;
}

static int all_chars(const char *s, const char *set)
{
    if (*s == '\0') return 0;
    for (; *s != '\0'; ++s) {
        if (strchr(set, *s) == NULL) return 0;
    }
    return 1;
}

/* Classifies a cache directory entry by its name alone. Returns the length of
 * its slot key (prefix plus 16 hex digits) for exactly the names hacman
 * creates, and 0 for anything else. */
static size_t parse_entry(const char *name, gc_key_kind *kind, gc_entry_kind *entry)
{
    static const struct {
        const char *prefix;
        gc_key_kind kind;
    } prefixes[] = {
        {"p-", GC_KEY_P},
        {"c-", GC_KEY_C},
        {"url-", GC_KEY_URL},
        {"cmd-", GC_KEY_CMD},
    };
    const char *rest = NULL;
    size_t      i, len = 0;

    for (i = 0; i < sizeof(prefixes) / sizeof(prefixes[0]); ++i) {
        len = strlen(prefixes[i].prefix);
        if (strncmp(name, prefixes[i].prefix, len) == 0) {
            *kind = prefixes[i].kind;
            rest  = name + len;
            break;
        }
    }
    if (rest == NULL) return 0;
    for (i = 0; i < GC_KEY_HEX; ++i) {
        if (rest[i] == '\0' || strchr("0123456789abcdef", rest[i]) == NULL) return 0;
    }
    rest += GC_KEY_HEX;

    if (*rest == '\0') {
        *entry = GC_ENTRY_RECORD;
    } else if (strcmp(rest, ".work") == 0) {
        *entry = GC_ENTRY_WORK;
    } else if (strcmp(rest, ".lock") == 0) {
        *entry = GC_ENTRY_LOCK;
    } else if (strncmp(rest, ".tmp.", 5) == 0 && all_chars(rest + 5, "0123456789")) {
        *entry = GC_ENTRY_TMP;
    } else if (strncmp(rest, ".trash-", 7) == 0 && all_chars(rest + 7, "0123456789abcdef")) {
        *entry = GC_ENTRY_TRASH;
    } else {
        return 0;
    }
    return len + GC_KEY_HEX;
}

/* 16 hex digits that differ between processes and calls. They only need to
 * avoid collisions between trash names; rename() refuses a non-empty target,
 * and the caller retries with fresh digits then. */
static void random_hex(char out17[17])
{
    static unsigned long counter;
    struct {
        long          sec, nsec, pid;
        unsigned long counter;
    } seed;
    struct timespec ts;

    memset(&seed, 0, sizeof(seed));
    clock_gettime(CLOCK_REALTIME, &ts);
    seed.sec     = (long)ts.tv_sec;
    seed.nsec    = (long)ts.tv_nsec;
    seed.pid     = (long)getpid();
    seed.counter = ++counter;
    hm_hash_hex((const char *)&seed, sizeof(seed), out17);
}

/* Closes every descriptor from `first` up. */
static void close_from(int first)
{
    long max, fd;

#if defined(__linux__) && defined(SYS_close_range)
    if (syscall(SYS_close_range, (unsigned int)first, ~0U, 0) == 0) return;
#endif
    max = sysconf(_SC_OPEN_MAX);
    if (max < 0 || max > 65536) max = 65536;
    for (fd = first; fd < max; ++fd) close((int)fd);
}

/* Cuts every tie to the invoking process that could make someone wait for
 * this one, then drops to the lowest CPU and I/O priority. */
static void detach_worker(void)
{
    sigset_t none;
    int      sig, fd;

    /* hacman may be in the middle of forwarding signals to a setup. */
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL);
    for (sig = 1; sig < 65; ++sig) (void)signal(sig, SIG_DFL);

    if (chdir("/") != 0) {
        /* Paths are absolute; the cwd only matters for unmounting. */
    }
    fd = open("/dev/null", O_RDWR);
    if (fd >= 0) {
        dup2(fd, 0);
        dup2(fd, 1);
        dup2(fd, 2);
    }
    close_from(3);

    (void)setpriority(PRIO_PROCESS, 0, 19);
#if defined(__linux__) && defined(SYS_ioprio_set)
    /* IOPRIO_WHO_PROCESS, this process, IOPRIO_CLASS_IDLE. */
    (void)syscall(SYS_ioprio_set, 1, 0, 3 << 13);
#endif
}

/* Takes the lock that serializes cleanup workers. `wait` blocks until it is
 * free; otherwise a busy lock returns -2. Other failures return -1. */
static int lock_gc(const char *dir, int wait)
{
    char         path[HM_PATH_MAX + 16];
    struct flock lock;
    int          fd;

    if (join_path(path, sizeof(path), dir, GC_LOCK_NAME) != 0) return -1;
    fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return -1;

    memset(&lock, 0, sizeof(lock));
    lock.l_type   = F_WRLCK;
    lock.l_whence = SEEK_SET;
    for (;;) {
        if (fcntl(fd, wait ? F_SETLKW : F_SETLK, &lock) == 0) return fd;
        if (errno == EINTR) continue;
        close(fd);
        return (errno == EACCES || errno == EAGAIN) ? -2 : -1;
    }
}

/* Opens gc.log for this worker. `truncate` starts a fresh log; trash sweeps
 * append to whatever the last full pass wrote. */
static void open_log(const char *dir, int truncate)
{
    char path[HM_PATH_MAX + 16];

    if (join_path(path, sizeof(path), dir, GC_LOG_NAME) != 0) return;
    log_fd = open(path,
                  O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW | (truncate ? O_TRUNC : O_APPEND),
                  0600);
}

/* Names of every trash entry in `dir`, collected before any is removed so the
 * directory is not modified while it is being read. Returns the count, with
 * the malloc'd array in *out, or -1 if the directory cannot be read. */
static long list_trash(const char *dir, char ***out)
{
    DIR           *d = opendir(dir);
    struct dirent *e;
    char         **names = NULL;
    long           count = 0, cap = 0;

    *out = NULL;
    if (d == NULL) return -1;
    while ((e = readdir(d)) != NULL) {
        gc_key_kind   kind;
        gc_entry_kind entry;

        if (parse_entry(e->d_name, &kind, &entry) == 0 || entry != GC_ENTRY_TRASH) continue;
        if (count == cap) {
            char **grown;
            cap   = cap ? cap * 2 : 16;
            grown = (char **)realloc(names, (size_t)cap * sizeof(*names));
            if (grown == NULL) break;
            names = grown;
        }
        names[count] = strdup(e->d_name);
        if (names[count] != NULL) ++count;
    }
    closedir(d);
    *out = names;
    return count;
}

/* Removes every trash entry. Each failure is logged and skipped; it never
 * stops the sweep. */
static void sweep_trash(const char *dir, int dry_run)
{
    char **names;
    char   path[HM_PATH_MAX + 64];
    long   i, count = list_trash(dir, &names);

    if (count < 0) {
        gc_log("error: %s: cannot read the cache directory: %s\n", dir, strerror(errno));
        return;
    }
    for (i = 0; i < count; ++i) {
        if (join_path(path, sizeof(path), dir, names[i]) != 0) {
            gc_log("error: %s: path too long\n", names[i]);
        } else if (dry_run) {
            gc_log("would remove %s (trash)\n", names[i]);
        } else if (hm_remove_tree(path) == 0) {
            gc_log("removed %s (trash)\n", names[i]);
        } else {
            gc_log("error: %s: cannot remove trash, kept for the next pass\n", names[i]);
        }
        free(names[i]);
    }
    free(names);
}

static void worker_main(const char *dir, gc_mode mode)
{
    int lock_fd;

    detach_worker();
    /* A trash sweep waits for a running worker instead of leaving: that
     * worker may have listed the directory before this trash existed. */
    lock_fd = lock_gc(dir, 1);
    if (lock_fd < 0) _exit(0);
    open_log(dir, 0);
    /* Messages from hm_remove_tree() go to stderr; keep them in the log. */
    if (log_fd >= 0) dup2(log_fd, 2);
    if (mode == GC_MODE_TRASH) {
        gc_log("trash sweep at %ld\n", (long)time(NULL));
        sweep_trash(dir, 0);
    }
    _exit(0);
}

/* Starts a fully detached worker for `dir`. If that fails, nothing is lost:
 * whatever it would have removed waits for the next worker. */
static void spawn_worker(const char *dir, gc_mode mode)
{
    pid_t child;
    int   status;

    child = fork();
    if (child < 0) return;
    if (child == 0) {
        /* The intermediate child leads a new session and exits at once, so
         * the worker is reparented to init (or the nearest subreaper) and
         * can never reacquire a controlling terminal. */
        if (setsid() < 0) _exit(0);
        if (fork() == 0) worker_main(dir, mode);
        _exit(0);
    }
    while (waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
}

int hm_workdir_discard(const char *workdir)
{
    char   trash[HM_PATH_MAX + 32];
    char   dir[HM_PATH_MAX + 1];
    char   rnd[17];
    size_t n = strlen(workdir), base, slash;
    int    attempt;

    /* Only a slot's own <key>.work can turn into <key>.trash-<random>. */
    if (n < 5 || strcmp(workdir + n - 5, ".work") != 0 || n + 32 > sizeof(trash)) {
        return hm_remove_tree(workdir);
    }
    base = n - 5;
    for (slash = base; slash > 0 && workdir[slash - 1] != '/'; --slash) {
    }
    if (slash < 2 || slash > sizeof(dir)) return hm_remove_tree(workdir);
    memcpy(dir, workdir, slash - 1);
    dir[slash - 1] = '\0';

    for (attempt = 0; attempt < 8; ++attempt) {
        random_hex(rnd);
        memcpy(trash, workdir, base);
        memcpy(trash + base, ".trash-", 7);
        memcpy(trash + base + 7, rnd, sizeof(rnd));

        if (rename(workdir, trash) == 0) {
            if (!hm_gc_enabled()) {
                /* The slot is already empty. Trash that cannot be removed
                 * now (the error is reported) waits for a later sweep. */
                (void)hm_remove_tree(trash);
            } else {
                spawn_worker(dir, GC_MODE_TRASH);
            }
            return 0;
        }
        if (errno == ENOENT) return 0; /* nothing to discard */
        if (errno != EEXIST && errno != ENOTEMPTY) break;
    }
    /* Renaming is not possible here; fall back to removing it in place. */
    return hm_remove_tree(workdir);
}

/* hacman - set a program up, then get out of the way.
 *
 * hacman is a shim: `hacman [OPTIONS] FILE [ARGS...]` makes sure the thing FILE
 * describes is set up - a URL checked and installed, or a command run - and
 * then execs the program named by bin-path with everything that followed FILE.
 * Options therefore have to come *before* FILE; every argument after it belongs
 * to the program, including the ones that look like hacman's own.
 *
 * One input file describes one project. main() is the fast path and is written
 * to keep the work between exec() and the first decision as small as possible:
 *
 *   read the .siml file (one open/read/close)
 *     -> parse it into a static struct (zero copies, zero allocations)
 *       -> read this project's cache record (one open/read/close)
 *         -> decide from the schedule whether to do anything at all
 *
 * Nothing beyond that happens unless the schedule says the project is due, and
 * nothing is recorded unless the work that followed actually succeeded. */

#include "hacman.h"

#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "config.h"

/* Exit codes */
#define HM_EXIT_OK         0
#define HM_EXIT_USAGE      1
#define HM_EXIT_FAILED     2
#define HM_EXIT_CHANGED    10 /* --check-only / --dry-run found changes */
#define HM_ENV_OPTIONS_MAX 4096
#define HM_ENV_ARG_MAX     64

static char       config_buf[HM_CONFIG_MAX];
static char       canonical_source_path[HM_PATH_MAX + 1];
static char       env_options_buf[HM_ENV_OPTIONS_MAX + 1];
static char      *env_options_argv[HM_ENV_ARG_MAX];
static hm_project project;
static hm_cache   cache;
/* The cache directory once resolved, for the cleanup trigger in finish(). */
static const char *gc_dir;

typedef struct {
    const char *file;
    char      **prog_argv; /* &argv[FILE], reused as the program's argv */
    const char *cache_dir;
    int         check_only;
    int         dry_run;
    int         force;
    int         adopt;
    int         plan;
    int         unpack;
    int         gc;
    int         verbose;
    int         trace;
    int         timeout;
} hm_opts;

static const char usage_text[] =
    "usage: hacman [OPTIONS] FILE [ARGS...]\n"
    "       hacman --unpack FILE TARGET\n"
    "       hacman --gc [--dry-run]\n"
    "\n"
    "Checks the URL described by a SIML project file and runs its install script\n"
    "when that URL changed, or - for a file that describes a command instead -\n"
    "runs that command no more often than its schedule allows. FILE describes\n"
    "exactly one project; \"-\" reads it from standard input.\n"
    "\n"
    "When the project names a bin-path, hacman execs it once the setup is done and\n"
    "forwards ARGS to it. Options must therefore come before FILE - everything\n"
    "after FILE belongs to the program. HACMAN may contain options to prepend.\n"
    "\n"
    "options:\n"
    "  -c, --check-only    check only, never install or run (exit 10 if due)\n"
    "  -n, --dry-run       report what would happen, change nothing\n"
    "  -f, --force         ignore the schedule and act now\n"
    "  -a, --adopt         record the current state without installing or running\n"
    "  -p, --plan          print what FILE resolves to, as SIML, and exit\n"
    "      --unpack        extract embedded files and scripts into TARGET\n"
    "      --gc            remove unreachable cache slots now (see also HACMAN_GC)\n"
    "      --cache DIR     cache directory (default: ~/.cache/hacman)\n"
    "  -t, --timeout SECS  per-request timeout (default: 15)\n"
    "  -v, --verbose       report an unchanged or skipped project too\n"
    "  -x, --trace         show and trace command and install shells\n"
    "  -h, --help          show this help\n"
    "  -V, --version       show the version\n"
    "\n"
    "environment read by hacman:\n"
    "  HACMAN              options prepended before command-line options\n"
    "  HACMAN_CACHE        cache directory overridden by --cache\n"
    "  HACMAN_DEBUG=0|1    report decisions and stream shell-traced setup live\n"
    "  HACMAN_GC=0|1       0 disables the background cache cleanup\n"
    "  HACMAN_KEEP_TEMP=1  keep generated install and response files\n"
    "\n"
    "environment exported to setup code:\n"
    "  HACMAN_NAME         project name (commands and install scripts)\n"
    "  HACMAN_WORKDIR      command working directory\n"
    "  HACMAN_URL          checked URL\n"
    "  HACMAN_CHECK        etag, hash or version\n"
    "  HACMAN_VERSION      newly observed marker\n"
    "  HACMAN_PREVIOUS     previous marker, empty on first sight\n"
    "  HACMAN_RESPONSE     downloaded response path when available\n"
    "\n"
    "build.sh environment:\n"
    "  HACMAN_CC           compiler to use\n"
    "  HACMAN_STATIC=0|1   disable or enable static linking\n"
    "  HACMAN_GLIBC=0|1    disallow or allow fallback from musl to glibc\n"
    "\n"
    "exit codes: 0 ok, 1 usage/config error, 2 a check, install or command failed,\n"
    "            10 work is pending with --check-only/--dry-run\n";

/* "45s", "12m", "3h07m", "5d" - enough to answer "when will it check again?" */
static void fmt_duration(long secs, char *out, size_t cap)
{
    hm_str s;
    char   tmp[32];
    char   unit;
    size_t n = 0;
    long   v;

    if (secs < 60) {
        v    = secs;
        unit = 's';
    } else if (secs < 3600) {
        v    = secs / 60;
        unit = 'm';
    } else if (secs < 86400) {
        v    = secs / 3600;
        unit = 'h';
    } else {
        v    = secs / 86400;
        unit = 'd';
    }

    {
        char          digits[24];
        size_t        d = 0;
        unsigned long x = (unsigned long)(v < 0 ? 0 : v);
        do {
            digits[d++] = (char)('0' + (x % 10));
            x /= 10;
        } while (x > 0 && d < sizeof(digits));
        while (d > 0 && n + 1 < sizeof(tmp)) tmp[n++] = digits[--d];
    }
    if (n + 1 < sizeof(tmp)) tmp[n++] = unit;
    s.ptr = tmp;
    s.len = n;
    hm_str_copy(out, cap, s);
}

static int opt_is(const char *arg, const char *shrt, const char *lng)
{
    return strcmp(arg, shrt) == 0 || strcmp(arg, lng) == 0;
}

static int env_space(char ch)
{
    return ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' || ch == '\f' || ch == '\v';
}

/* Splits HACMAN without invoking a shell. Quotes and backslashes only group or
 * escape bytes; expansion has already been performed by the caller's shell. */
static int parse_env_words(const char *value, int *argc_out)
{
    const char *read;
    char       *write;
    size_t      len;
    int         argc = 0;

    len = strnlen(value, sizeof(env_options_buf));
    if (len >= sizeof(env_options_buf)) {
        hm_err("hacman: HACMAN is longer than %u bytes\n", (unsigned long)HM_ENV_OPTIONS_MAX);
        return -1;
    }
    memcpy(env_options_buf, value, len + 1);
    read  = env_options_buf;
    write = env_options_buf;

    while (*read != '\0') {
        char quote = '\0';

        while (env_space(*read)) ++read;
        if (*read == '\0') break;
        if (argc == HM_ENV_ARG_MAX) {
            hm_err("hacman: HACMAN contains more than %u arguments\n",
                   (unsigned long)HM_ENV_ARG_MAX);
            return -1;
        }
        env_options_argv[argc++] = write;

        while (*read != '\0' && (quote != '\0' || !env_space(*read))) {
            if (*read == '\\') {
                ++read;
                if (*read == '\0') {
                    hm_err("hacman: HACMAN ends with an incomplete escape\n");
                    return -1;
                }
                *write++ = *read++;
            } else if (*read == '\'' || *read == '"') {
                if (quote == '\0') {
                    quote = *read++;
                } else if (quote == *read) {
                    quote = '\0';
                    ++read;
                } else {
                    *write++ = *read++;
                }
            } else {
                *write++ = *read++;
            }
        }
        if (quote != '\0') {
            hm_err("hacman: HACMAN contains an unterminated quote\n");
            return -1;
        }
        while (env_space(*read)) ++read;
        *write++ = '\0';
    }

    *argc_out = argc;
    return 0;
}

/* Parses one argument source. HACMAN is options-only; the real argv owns FILE
 * and its address is retained so exec can reuse the trailing argument vector. */
static int parse_arg_list(int argc, char **argv, int first, int env_only, hm_opts *o)
{
    int i;

    for (i = first; i < argc; ++i) {
        const char *a = argv[i];

        /* The first non-option is FILE, and it ends hacman's own arguments:
         * the rest is the program's, however it is spelled. */
        if (a[0] != '-' || strcmp(a, "-") == 0) {
            if (env_only) {
                hm_err("hacman: HACMAN may contain options only (found '%s')\n", a);
                return -1;
            }
            o->file      = a;
            o->prog_argv = &argv[i];
            return 0;
        }

        if (opt_is(a, "-c", "--check-only")) {
            o->check_only = 1;
        } else if (opt_is(a, "-n", "--dry-run")) {
            o->dry_run = 1;
        } else if (opt_is(a, "-f", "--force")) {
            o->force = 1;
        } else if (opt_is(a, "-a", "--adopt")) {
            o->adopt = 1;
        } else if (opt_is(a, "-p", "--plan")) {
            o->plan = 1;
        } else if (strcmp(a, "--unpack") == 0) {
            o->unpack = 1;
        } else if (strcmp(a, "--gc") == 0) {
            /* In HACMAN it would turn every launch into a usage error. */
            if (env_only) {
                hm_err("hacman: HACMAN cannot contain --gc\n");
                return -1;
            }
            o->gc = 1;
        } else if (opt_is(a, "-v", "--verbose")) {
            o->verbose = 1;
        } else if (opt_is(a, "-x", "--trace")) {
            o->trace = 1;
        } else if (opt_is(a, "-h", "--help")) {
            hm_out("%s", usage_text);
            hm_out_flush();
            return 1;
        } else if (opt_is(a, "-V", "--version")) {
            hm_out("hacman %s\n", hm_version());
            hm_out_flush();
            return 1;
        } else if (strcmp(a, "--cache") == 0) {
            if (++i >= argc) {
                hm_err("hacman: --cache needs a directory\n");
                return -1;
            }
            o->cache_dir = argv[i];
        } else if (opt_is(a, "-t", "--timeout")) {
            unsigned long v;
            hm_str        s;
            if (++i >= argc) {
                hm_err("hacman: --timeout needs a number\n");
                return -1;
            }
            s.ptr = argv[i];
            s.len = strlen(argv[i]);
            if (hm_parse_ulong(s, &v) != 0 || v == 0) {
                hm_err("hacman: invalid timeout '%s'\n", argv[i]);
                return -1;
            }
            o->timeout = (int)v;
        } else {
            hm_err("hacman: unknown option '%s'\n%s", a, usage_text);
            return -1;
        }
    }
    return 0;
}

static int parse_args(int argc, char **argv, hm_opts *o)
{
    const hm_env *startup = hm_env_get();
    const char   *env;
    int           env_argc;
    int           rc;

    memset(o, 0, sizeof(*o));
    o->timeout = 15;

    env = startup->debug;
    if (env != NULL && env[0] != '\0') {
        if (strcmp(env, "1") == 0) {
            /* Debug mode combines decision reporting with the live shell
             * tracing path used by -x, avoiding buffered setup output. */
            o->verbose = 1;
            o->trace   = 1;
        } else if (strcmp(env, "0") != 0) {
            hm_err("hacman: HACMAN_DEBUG must be 0 or 1\n");
            return -1;
        }
    }

    /* Validated here so that a typo cannot silently leave the background
     * cleanup on or off; hm_gc_enabled() then only distinguishes "0". */
    env = startup->gc;
    if (env != NULL && env[0] != '\0' && strcmp(env, "0") != 0 && strcmp(env, "1") != 0) {
        hm_err("hacman: HACMAN_GC must be 0 or 1\n");
        return -1;
    }

    env = startup->options;
    if (env != NULL && env[0] != '\0') {
        if (parse_env_words(env, &env_argc) != 0) return -1;
        rc = parse_arg_list(env_argc, env_options_argv, 0, 1, o);
        if (rc != 0) return rc;
    }
    /* Real command-line options come later and therefore override scalar
     * settings such as --cache and --timeout from HACMAN. */
    return parse_arg_list(argc, argv, 1, 0, o);
}

/* The scheduling decision - the whole point of the fast path. Returns 1 when
 * the project must be acted on now, 0 when its schedule says "not yet". */
static int is_due(const hm_project *p, const hm_cache *c, long now, const hm_opts *o,
                  long *wait_out, int check_bin)
{
    long elapsed;

    if (o->force) return 1;

    /* A missing handoff program is never a useful cache hit. This especially
     * matters for relative bin paths stored in cache-owned sandbox workdirs. */
    if (check_bin && p->bin_cached && access(p->bin_path, X_OK) != 0) return 1;

    /* An embedded project's record has a stable path but an identity that
     * changes with every edit of the project file. Changed inputs
     * and a missing executable always require setup. Otherwise embedded
     * commands remain content-driven unless their file explicitly opts into
     * periodic runs with `schedule`. */
    if (p->file_count > 0) {
        if (!c->known) return 1;
        if (!p->schedule_explicit || p->sched_kind == HM_SCHED_NEVER) return 0;
    }

    if (p->sched_kind == HM_SCHED_ALWAYS) return 1;
    if (p->sched_kind == HM_SCHED_NEVER) {
        *wait_out = -1;
        return 0;
    }
    if (c->last_check == 0) return 1; /* never done */

    elapsed = now - c->last_check;
    if (elapsed < 0) return 1; /* clock moved backwards; act rather than stall */
    if (elapsed >= p->sched_interval) return 1;

    *wait_out = p->sched_interval - elapsed;
    return 0;
}

/* Explains a cache hit without adding work to the quiet fast path. */
static void report_skip(const hm_project *p, const hm_opts *o, long wait)
{
    char left[32];

    if (!o->verbose) return;
    if (p->file_count > 0 && (!p->schedule_explicit || p->sched_kind == HM_SCHED_NEVER)) {
        hm_out("skip     %S (embedded inputs unchanged)\n", p->name);
    } else if (wait < 0) {
        hm_out("skip     %S (schedule: never)\n", p->name);
    } else {
        fmt_duration(wait, left, sizeof(left));
        hm_out("skip     %S (next run in %s)\n", p->name, left);
    }
}

/* Share the handoff between completed setup and the speculative cache hit. */
static void exec_program(const hm_project *p, const hm_opts *o)
{
    /* FILE's argv slot becomes argv[0] for the program; the remaining arguments
     * are already NUL-terminated and need no copying. Keep this handoff on the
     * fast path: hacman's stdout uses hm_out, already flushed above, rather
     * than stdio. Setup stdout belongs to child processes, not this process. */
    o->prog_argv[0] = (char *)p->bin_path;
    hm_err_stream_end();
    execv(p->bin_path, o->prog_argv);
    /* A failed cached handoff can fall back to setup. Keep the original FILE
     * argument intact for that path and for a later handoff attempt. */
    o->prog_argv[0] = (char *)o->file;
}

/* Starts the daily cleanup if it is due, at most once per run. Inspection
 * modes promise to change nothing and leave it alone. */
static void maybe_gc(const hm_opts *o)
{
    static int checked;

    if (checked || gc_dir == NULL) return;
    checked = 1;
    if (o->plan || o->check_only || o->dry_run) return;
    hm_gc_maybe(gc_dir);
}

/* A content-addressed slot has no project file whose disappearance would
 * tell the cleanup it is unreachable; it expires when unused instead. Every
 * cache hit moves the record's mtime to mark the use. Path-keyed slots pay
 * nothing here. */
static void note_use(const hm_cache *c, const hm_opts *o)
{
    if (!c->content_addressed || !c->known || o->check_only || o->dry_run) return;
    (void)utimensat(AT_FDCWD, c->path, NULL, AT_SYMLINK_NOFOLLOW);
}

/* Only a completed setup can hand over the program, and inspection modes
 * report instead of executing. Flush hacman's output before either outcome. */
static int finish(const hm_project *p, const hm_opts *o, int rc)
{
    hm_out_flush();
    maybe_gc(o);

    if (rc != HM_EXIT_OK || p->bin_path[0] == '\0') return rc;
    if (o->plan || o->check_only || o->dry_run || o->adopt) return rc;

    exec_program(p, o);

    hm_err("hacman: cannot execute %s: %s\n", p->bin_path, strerror(errno));
    return 127;
}

/* Release slow-path serialization before handing control to the configured
 * program or returning an error to the caller. */
static int finish_locked(const hm_project *p, const hm_opts *o, int lock_fd, int rc)
{
    hm_cache_unlock(lock_fd);
    return finish(p, o, rc);
}

/* A sandboxed project does not know its cache work directory until its cache
 * identity has been built. Resolve its relative bin-path once that directory
 * is available, before either the plan or the eventual exec sees it. */
static int resolve_cached_bin(hm_project *p, const hm_cache *c, const char *file)
{
    size_t base_len, bin_len;

    if (p->bin_path[0] == '\0' || p->bin_path[0] == '/') return 0;

    base_len = strlen(c->workdir);
    bin_len  = strlen(p->bin_path);
    if (base_len + 1 + bin_len > HM_PATH_MAX) {
        hm_err("hacman: %s: resolved bin-path is too long\n", file);
        return -1;
    }

    /* Shift the short relative path in place, avoiding a temporary buffer and
     * a second copy of the entire resolved path on every cached launch. */
    memmove(p->bin_path + base_len + 1, p->bin_path, bin_len + 1);
    memcpy(p->bin_path, c->workdir, base_len);
    p->bin_path[base_len] = '/';
    return 0;
}

/* Linux exposes the already-resolved path of an open file in procfs. This
 * replaces realpath's per-component symlink probes and allocation with one
 * readlink. Keep realpath as the fallback when procfs is unavailable or the
 * file was unlinked. A descriptor that is no file system object at all, such
 * as the pipe behind `/dev/fd/N` from process substitution, has no path to
 * resolve: then NULL is returned and *pathless is set. */
static char *resolve_source_path(int fd, const char *file, int *pathless)
{
    *pathless = 0;
#ifdef __linux__
    static const char prefix[]  = "/proc/self/fd/";
    static const char deleted[] = " (deleted)";
    char              link_path[64], digits[24];
    size_t            pos = sizeof(prefix) - 1, count = 0;
    unsigned int      value = (unsigned int)fd;
    ssize_t           len;

    memcpy(link_path, prefix, pos);
    do {
        digits[count++] = (char)('0' + value % 10);
        value /= 10;
    } while (value != 0);
    while (count > 0) link_path[pos++] = digits[--count];
    link_path[pos] = '\0';

    len = readlink(link_path, canonical_source_path, sizeof(canonical_source_path));
    if (len > 0 && (size_t)len < sizeof(canonical_source_path) && canonical_source_path[0] == '/') {
        canonical_source_path[len] = '\0';
        /* procfs appends a synthetic suffix for an unlinked file. Resolving
         * the original name preserves the previous failure behavior and also
         * handles real filenames that happen to end in this suffix. */
        if ((size_t)len < sizeof(deleted) - 1 ||
            memcmp(canonical_source_path + len - (sizeof(deleted) - 1), deleted,
                   sizeof(deleted) - 1) != 0) {
            return canonical_source_path;
        }
    } else if (len > 0 && (size_t)len < sizeof(canonical_source_path)) {
        /* "pipe:[123]", "socket:[456]", "anon_inode:..." */
        *pathless = 1;
        return NULL;
    }
#else
    (void)fd;
#endif
    return realpath(file, NULL);
}

/* Only the portable/procfs fallback owns allocated storage. */
static void release_source_path(char *path)
{
    if (path != NULL && path != canonical_source_path) free(path);
}

/* A bin-path mapping without an entry for the invoked name falls back to its
 * first entry only when FILE is the project file itself rather than a
 * symlink under another name: a symlink must be listed to be allowed. This
 * runs only for such projects, before any setup, and costs at most one
 * readlink: `known` reuses an already resolved path, and a FILE that openat2
 * proved free of symlinks needs no resolution at all. */
static int confirm_default_bin(const hm_project *p, const char *file, int fd, int canonical,
                               const char *known)
{
    const char *own      = known;
    char       *resolved = NULL;
    hm_str      invoked  = hm_bin_name_of(file);
    int         same, pathless;

    if (canonical) return 0;
    if (own == NULL) own = resolved = resolve_source_path(fd, file, &pathless);
    if (own == NULL) {
        hm_err("hacman: %s: cannot resolve input path\n", file);
        return -1;
    }
    same = hm_str_eq_str(invoked, hm_bin_name_of(own));
    release_source_path(resolved);
    if (!same) {
        /* Name the allowed choices so a mistyped or unlisted symlink is
         * obvious. The list is bounded by the mapping limits. */
        char   names[HM_BIN_NAMES_MAX * (HM_BIN_NAME_MAX + 2)];
        size_t i, n = 0;

        for (i = 0; i < p->bin_name_count; ++i) {
            size_t k = strlen(p->bin_names[i]);
            if (i > 0) {
                names[n++] = ',';
                names[n++] = ' ';
            }
            memcpy(names + n, p->bin_names[i], k);
            n += k;
        }
        names[n] = '\0';
        hm_err("hacman: %s: '%S' is not one of the names in bin-path: %s\n", file, invoked, names);
        return -1;
    }
    return 0;
}

/* A command project: run it, and remember that only if it succeeded. */
static int run_command_project(const hm_project *p, hm_opts *o, long now, const char *cache_dir)
{
    if (o->check_only || o->dry_run) {
        hm_out("due      %S\n", p->name);
        hm_out_flush();
        return HM_EXIT_CHANGED;
    }

    if (!o->adopt) {
        if (o->verbose) hm_out("run      %S\n", p->name);
        hm_out_flush();
        /* A non-matching or absent record means this workspace may contain
         * outputs from different inputs or an interrupted run, so it starts
         * over empty. A merely due run keeps it: the command itself decides
         * what to refresh, e.g. an updater reusing its downloaded state. */
        if (!cache.known && hm_workdir_discard(cache.workdir) != 0) return HM_EXIT_FAILED;
        if (p->file_count > 0 && hm_materialize_files(p, cache.workdir) != 0) {
            return HM_EXIT_FAILED;
        }
        if (hm_command_run(p, cache.workdir, cache_dir, o->trace) != 0) {
            /* Nothing is written: the last run stays whatever it was, so the
             * next invocation tries again. */
            return HM_EXIT_FAILED;
        }
    }

    cache.last_check  = now;
    cache.last_change = now;
    return (hm_cache_save(&cache) != 0) ? HM_EXIT_FAILED : HM_EXIT_OK;
}

/* hacman --gc [--dry-run]: a cleanup pass in the foreground. */
static int run_gc(const hm_opts *o)
{
    const char *dir;

    if (o->file != NULL) {
        hm_err("hacman: --gc takes no FILE\n%s", usage_text);
        return HM_EXIT_USAGE;
    }
    if (o->plan || o->check_only || o->adopt || o->force || o->unpack) {
        hm_err("hacman: --gc combines only with --dry-run and --cache\n");
        return HM_EXIT_USAGE;
    }
    dir = hm_cache_dir(o->cache_dir);
    if (dir == NULL) {
        hm_err("hacman: HOME is not set; use --cache or HACMAN_CACHE\n");
        return HM_EXIT_USAGE;
    }
    return hm_gc_run(dir, o->dry_run) == 0 ? HM_EXIT_OK : HM_EXIT_FAILED;
}

int main(int argc, char **argv)
{
    hm_opts           o;
    const hm_project *p = &project;
    const char       *cache_dir;
    char             *source_path = NULL;
    char              identity[HM_IDENTITY_MAX + 1];
    hm_check_result   res;
    char              old_mark[HM_MARK_MAX + 1];
    long              len, now, wait = 0;
    int               rc, changed, missing_bin, source_fd, source_canonical, exec_check;
    int               is_stdin, pathless = 0;
    int               lock_fd = -1;

    rc = parse_args(argc, argv, &o);
    if (rc != 0) return (rc > 0) ? HM_EXIT_OK : HM_EXIT_USAGE;

    if (o.gc) return run_gc(&o);

    if (o.file == NULL) {
        hm_err("hacman: no project file given (use '-' to read standard input)\n%s", usage_text);
        return HM_EXIT_USAGE;
    }

    /* Unpacking consumes one destination instead of program arguments. Reject
     * other action modes before creating any output. */
    if (o.unpack) {
        if (o.prog_argv[1] == NULL || o.prog_argv[2] != NULL || o.prog_argv[1][0] == '\0') {
            hm_err("hacman: --unpack needs FILE and exactly one target directory\n");
            return HM_EXIT_USAGE;
        }
        if (o.plan || o.check_only || o.dry_run || o.adopt || o.force) {
            hm_err("hacman: --unpack cannot be combined with other action modes\n");
            return HM_EXIT_USAGE;
        }
    }

    /* Startup usage stays plain; project diagnostics need line prefixes. */
    hm_err_prefix();
    is_stdin = strcmp(o.file, "-") == 0;
    len      = hm_read_all(o.file, config_buf, sizeof(config_buf), &source_fd, &source_canonical);
    if (len < 0) return HM_EXIT_USAGE;

    /* Standard input has neither a display name nor an invoked name. */
    if (hm_config_parse(config_buf, (size_t)len, is_stdin ? "<stdin>" : o.file,
                        is_stdin ? NULL : o.file, &project, !o.unpack) != 0) {
        if (source_fd >= 0) close(source_fd);
        return HM_EXIT_USAGE;
    }

    if (o.unpack) {
        if (source_fd >= 0) close(source_fd);
        return hm_unpack(p, o.prog_argv[1]) == 0 ? HM_EXIT_OK : HM_EXIT_FAILED;
    }

    if (project.bin_path[0] != '\0') {
        /* As a shim, hacman must leave stdout to the program it execs. */
        hm_out_target(2);
    } else if (o.prog_argv[1] != NULL) {
        if (source_fd >= 0) close(source_fd);
        hm_err("hacman: %s: arguments after FILE need a 'bin-path' to forward "
               "them to\n",
               o.file);
        return HM_EXIT_USAGE;
    }

    /* A canonical input path gives every project one slot across content
     * changes and hacman upgrades, so neither leaves an orphaned work
     * directory behind. The open descriptor makes relative and symlinked
     * spellings of the same input agree without walking the path again.
     * Standard input and pipes have no path and fall back to a
     * content-addressed slot. */
    if (!is_stdin) {
        if (source_canonical) {
            /* openat2 already checked every component of this absolute path.
             * Its bounded spelling can be used directly as the cache key. */
            strcpy(canonical_source_path, o.file);
            source_path = canonical_source_path;
        } else {
            source_path = resolve_source_path(source_fd, o.file, &pathless);
        }
        close(source_fd);
        source_fd = -1;
        if (source_path == NULL && !pathless) {
            hm_err("hacman: %s: cannot resolve input path\n", o.file);
            return HM_EXIT_USAGE;
        }
        if (source_path != NULL && strlen(source_path) > HM_PATH_MAX) {
            hm_err("hacman: %s: canonical input path is too long\n", o.file);
            release_source_path(source_path);
            return HM_EXIT_USAGE;
        }
    }
    if (project.bin_choice == HM_BIN_DEFAULT && !is_stdin &&
        confirm_default_bin(p, o.file, source_fd, source_canonical, source_path) != 0) {
        if (source_fd >= 0) close(source_fd);
        release_source_path(source_path);
        return HM_EXIT_USAGE;
    }
    if (source_fd >= 0) close(source_fd);

    cache_dir = hm_cache_dir(o.cache_dir);
    if (cache_dir == NULL) {
        release_source_path(source_path);
        hm_err("hacman: HOME is not set; use --cache or HACMAN_CACHE\n");
        return HM_EXIT_USAGE;
    }
    hm_identity_build(config_buf, (size_t)len, identity, sizeof(identity));
    hm_cache_init(&cache, cache_dir, source_path, identity);
    gc_dir = cache_dir;
    release_source_path(source_path);
    if (resolve_cached_bin(&project, &cache, o.file) != 0) {
        return HM_EXIT_USAGE;
    }

    /* --plan answers "what does this file mean?" and stops there: no reads, no
     * clock, no network, so its output is reproducible. */
    if (o.plan) {
        hm_out_target(1);
        hm_plan_print(p, &cache);
        hm_out_flush();
        return HM_EXIT_OK;
    }

    if (hm_cache_load(&cache) != 0) return HM_EXIT_USAGE;

    now = (long)time(NULL);

    /* On quiet real handoffs, exec itself proves the cached program exists
     * and is executable. Avoid a separate access syscall on successful runs.
     * Inspection and verbose modes still check first so their reports remain
     * accurate, and the locked slow path always rechecks before doing work. */
    exec_check = p->bin_cached && !o.verbose && !o.check_only && !o.dry_run && !o.adopt;
    if (!is_due(p, &cache, now, &o, &wait, !exec_check)) {
        note_use(&cache, &o);
        if (exec_check) {
            int exec_error;

            hm_out_flush();
            maybe_gc(&o);
            exec_program(p, &o);
            exec_error = errno;
            /* Repair precisely the cases that the previous access probe would
             * have treated as missing. A bad format or missing interpreter
             * must still report the exec error without rerunning setup. */
            if (access(p->bin_path, X_OK) == 0) {
                hm_err("hacman: cannot execute %s: %s\n", p->bin_path, strerror(exec_error));
                return 127;
            }
        } else {
            report_skip(p, &o, wait);
            return finish(p, &o, HM_EXIT_OK);
        }
    }

    /* Serialize only real slow-path work, leaving the overwhelmingly common
     * cache-hit path completely lock-free. After acquiring the lock, reload
     * and recheck: a process that waited for another updater will see its
     * completed record and go directly to the cached program. */
    if (!o.check_only && !o.dry_run) {
        lock_fd = hm_cache_lock(&cache);
        if (lock_fd < 0) return HM_EXIT_FAILED;
        if (hm_cache_load(&cache) != 0) {
            hm_cache_unlock(lock_fd);
            return HM_EXIT_USAGE;
        }
        now  = (long)time(NULL);
        wait = 0;
        if (!is_due(p, &cache, now, &o, &wait, 1)) {
            note_use(&cache, &o);
            report_skip(p, &o, wait);
            return finish_locked(p, &o, lock_fd, HM_EXIT_OK);
        }
    }

    if (p->kind == HM_KIND_COMMAND) {
        return finish_locked(p, &o, lock_fd, run_command_project(p, &o, now, cache_dir));
    }

    if (hm_check(p, o.timeout, &res) != 0) {
        /* Nothing is recorded: a failed request must not push the next attempt
         * into the future. */
        return finish_locked(p, &o, lock_fd, HM_EXIT_FAILED);
    }

    hm_str_copy(old_mark, sizeof(old_mark), (hm_str){cache.mark, strlen(cache.mark)});
    /* A project hacman has never seen counts as changed, so a fresh checkout
     * installs on its first run. Use --adopt to record instead. */
    missing_bin = p->bin_cached && access(p->bin_path, X_OK) != 0;
    changed     = missing_bin || !cache.known || strcmp(old_mark, res.mark) != 0;

    if (!changed) {
        if (o.verbose) hm_out("ok       %S (%s)\n", p->name, res.mark);
        cache.last_check = now;
        return finish_locked(p, &o, lock_fd,
                             (hm_cache_save(&cache) != 0) ? HM_EXIT_FAILED : HM_EXIT_OK);
    }

    if (missing_bin && cache.known && strcmp(old_mark, res.mark) == 0) {
        hm_out("missing  %S %s\n", p->name, p->bin_path);
    } else if (!cache.known) {
        hm_out("new      %S %s\n", p->name, res.mark);
    } else {
        hm_out("changed  %S %s -> %s\n", p->name, old_mark, res.mark);
    }

    if (o.check_only || o.dry_run) return finish_locked(p, &o, lock_fd, HM_EXIT_CHANGED);

    if (!o.adopt) {
        /* --- slow path ----------------------------------------------- */
        hm_out_flush(); /* Preserve status ordering before setup starts. */
        /* Reaching an install means the record is invalid: a new mark, no
         * matching record, or a missing executable. Leftovers from earlier
         * or interrupted installs must not pile up, so every install starts
         * in an empty work directory. */
        if (hm_workdir_discard(cache.workdir) != 0) {
            return finish_locked(p, &o, lock_fd, HM_EXIT_FAILED);
        }
        if (hm_install(p, old_mark, res.mark, &res, cache.workdir, cache_dir, o.trace) != 0) {
            /* Nothing is written, so the next run repeats check and install. */
            return finish_locked(p, &o, lock_fd, HM_EXIT_FAILED);
        }
    }

    hm_str_copy(cache.mark, sizeof(cache.mark), (hm_str){res.mark, strlen(res.mark)});
    cache.last_check  = now;
    cache.last_change = now;

    return finish_locked(p, &o, lock_fd,
                         (hm_cache_save(&cache) != 0) ? HM_EXIT_FAILED : HM_EXIT_OK);
}

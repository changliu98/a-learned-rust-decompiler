/* Restrict a child to explicit filesystem inputs with Linux Landlock.
 * Built by the image's C compiler into the immutable framework snapshot.
 * This is a file boundary inside the existing no-network training container;
 * failure to install the policy always stops execution.
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/landlock.h>
#include <linux/seccomp.h>
#include <poll.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static void refuse(const char *operation) {
    fprintf(stderr, "filesystem isolation refused: %s: %s\n", operation, strerror(errno));
    exit(125);
}

/* Landlock's file policy does not block loopback or other process-memory
 * channels. No sockets or IPC handles enter on inherited descriptors, and
 * these syscalls cannot create another channel to training labels. The
 * framework supports x86-64 ELF; refuse alternate syscall ABIs, including
 * x32, rather than admitting an unchecked syscall number through the filter.
 */
#if !defined(__x86_64__)
#error "the reader syscall boundary requires x86-64"
#endif
#define DENY_SYSCALL(name) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_##name, 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM)
#define DENY_ARGUMENT(name, argument, value) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_##name, 0, 4), \
    BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[argument])), \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, value, 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM), \
    BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr))
static int restrict_communication(int local_ipc, int job_signals) {
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, 0x40000000, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        DENY_SYSCALL(socket),
        /* Anonymous inherited pairs are needed by compiler child processes;
         * they cannot connect to another process or a named socket. */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_socketpair, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, local_ipc ? SECCOMP_RET_ALLOW : (SECCOMP_RET_ERRNO | EPERM)),
        /* The supervisor emulates positive-PID kill within this job's session.
         * Never continue a checked syscall: its numeric PID could be reused. */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_kill, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, job_signals ? SECCOMP_RET_USER_NOTIF : (SECCOMP_RET_ERRNO | EPERM)),
        /* No process can join an existing session. Keeping descendants here
         * makes session membership an unforgeable job boundary, including
         * after reparenting; a PID-ancestry walk would have reuse races. */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_setsid, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, job_signals ? (SECCOMP_RET_ERRNO | EPERM) : SECCOMP_RET_ALLOW),
        /* A later notification filter must not replace this broker. Ordinary
         * prctl operations, including child lifetime settings, remain usable. */
        DENY_SYSCALL(seccomp),
        DENY_ARGUMENT(prctl, 0, PR_SET_SECCOMP),
        DENY_SYSCALL(tkill), DENY_SYSCALL(tgkill),
        DENY_SYSCALL(rt_sigqueueinfo), DENY_SYSCALL(rt_tgsigqueueinfo),
        DENY_SYSCALL(pidfd_send_signal),
        /* Kernel-generated asynchronous I/O signals must not name a process
         * outside the job either. Regular descriptor operations remain free. */
        DENY_ARGUMENT(fcntl, 1, F_SETOWN),
        DENY_ARGUMENT(fcntl, 1, F_SETOWN_EX),
        DENY_ARGUMENT(fcntl, 1, F_SETSIG),
        DENY_ARGUMENT(ioctl, 1, 0x8901), /* FIOSETOWN */
        DENY_ARGUMENT(ioctl, 1, 0x8902), /* SIOCSPGRP */
        /* Keep child-exit notification conventional, including descendants
         * adopted by the supervisor. Threads use zero, processes SIGCHLD.
         * clone3 stores flags behind a pointer; ENOSYS requests libc's clone
         * fallback, whose scalar flags this filter can inspect without races. */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_clone3, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | ENOSYS),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_clone, 0, 6),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
        BPF_STMT(BPF_ALU | BPF_AND | BPF_K, 0xff),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0, 2, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SIGCHLD, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        DENY_SYSCALL(ptrace), DENY_SYSCALL(process_vm_readv),
        DENY_SYSCALL(process_vm_writev), DENY_SYSCALL(pidfd_getfd),
        DENY_SYSCALL(shmget), DENY_SYSCALL(shmat), DENY_SYSCALL(shmctl),
        DENY_SYSCALL(msgget), DENY_SYSCALL(msgsnd), DENY_SYSCALL(msgrcv),
        DENY_SYSCALL(semget), DENY_SYSCALL(semop), DENY_SYSCALL(semtimedop),
        /* io_uring can perform operations without their individual syscalls. */
        DENY_SYSCALL(io_uring_setup), DENY_SYSCALL(io_uring_enter),
        DENY_SYSCALL(io_uring_register),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW)
    };
    struct sock_fprog program = {.len = sizeof(filter) / sizeof(filter[0]), .filter = filter};
    if (job_signals) {
        int fd = syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER,
                         SECCOMP_FILTER_FLAG_NEW_LISTENER, &program);
        if (fd < 0) refuse("install job signal supervisor");
        return fd;
    }
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program))
        refuse("restrict reader communication");
    return -1;
}

/* Only this trusted supervisor retains a seccomp notification descriptor.
 * The learner receives stdin/stdout/stderr, with no control channel. */
static void send_listener(int socket_fd, int listener) {
    char byte = 0, control[CMSG_SPACE(sizeof(int))] = {0};
    struct iovec io = {.iov_base = &byte, .iov_len = 1};
    struct msghdr message = {.msg_iov = &io, .msg_iovlen = 1,
                            .msg_control = control, .msg_controllen = sizeof(control)};
    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    header->cmsg_level = SOL_SOCKET;
    header->cmsg_type = SCM_RIGHTS;
    header->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(header), &listener, sizeof(listener));
    if (sendmsg(socket_fd, &message, 0) != 1) refuse("send signal listener");
}

static int receive_listener(int socket_fd) {
    char byte, control[CMSG_SPACE(sizeof(int))] = {0};
    struct iovec io = {.iov_base = &byte, .iov_len = 1};
    struct msghdr message = {.msg_iov = &io, .msg_iovlen = 1,
                            .msg_control = control, .msg_controllen = sizeof(control)};
    ssize_t count;
    do { count = recvmsg(socket_fd, &message, MSG_CMSG_CLOEXEC); } while (count < 0 && errno == EINTR);
    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    if (count != 1 || (message.msg_flags & MSG_CTRUNC) || !header ||
        header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
        header->cmsg_len != CMSG_LEN(sizeof(int))) return -1;
    int fd;
    memcpy(&fd, CMSG_DATA(header), sizeof(fd));
    return fd;
}

static volatile sig_atomic_t stopping = 0;
static void child_event(int sig) { if (sig == SIGTERM || sig == SIGINT) stopping = sig; }

static int signal_member(pid_t session, pid_t target, int sig) {
    if (target <= 0 || target == session) return EPERM;
    int fd = syscall(SYS_pidfd_open, target, 0);
    if (fd < 0) return errno;
    /* The pidfd pins the recipient before the check. If the numeric PID was
     * reused during getsid(), signalling this fd returns ESRCH, never reaches
     * its replacement. A live recipient cannot leave this session (setsid is
     * filtered); external processes cannot enter an existing session. */
    int error = EPERM;
    if (getsid(target) == session) {
        error = syscall(SYS_pidfd_send_signal, fd, sig, NULL, 0) < 0 ? errno : 0;
    }
    close(fd);
    return error;
}

static void kill_session(pid_t session) {
    DIR *directory = opendir("/proc");
    if (!directory) refuse("enumerate job processes");
    struct dirent *entry;
    while ((entry = readdir(directory))) {
        char *end;
        long pid = strtol(entry->d_name, &end, 10);
        if (*entry->d_name && !*end && pid > 0 && pid <= INT32_MAX)
            signal_member(session, (pid_t)pid, SIGKILL);
    }
    closedir(directory);
}

static int supervise(int rules, int local_ipc, char **command) {
    pid_t session = getpid(), parent = getppid();
    if (getsid(0) != session) { errno = EINVAL; refuse("job signals require a new session"); }
    /* No capability, namespace, filesystem or network policy is relaxed. */
    struct sigaction action = {.sa_handler = child_event};
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGCHLD, &action, NULL) || sigaction(SIGALRM, &action, NULL) || sigaction(SIGTERM, &action, NULL) ||
        sigaction(SIGINT, &action, NULL) || prctl(PR_SET_CHILD_SUBREAPER, 1) ||
        prctl(PR_SET_PDEATHSIG, SIGTERM)) refuse("supervise job lifetime");
    if (getppid() != parent) return 125;
    int channel[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, channel)) refuse("signal listener channel");
    pid_t child = fork();
    if (child < 0) refuse("fork isolated job");
    if (!child) {
        close(channel[0]);
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != session) _exit(125);
        if (syscall(SYS_landlock_restrict_self, rules, 0)) refuse("restrict filesystem");
        close(rules);
        int listener = restrict_communication(local_ipc, 1);
        send_listener(channel[1], listener);
        close(listener);
        close(channel[1]);
        execvp(command[0], command);
        refuse("execute isolated command");
    }
    close(rules);
    close(channel[1]);
    int listener = receive_listener(channel[0]);
    close(channel[0]);
    int status = 125 << 8, root_done = 0, failed = listener < 0;
    struct seccomp_notif_sizes sizes = {0};
    struct seccomp_notif *request = NULL;
    struct seccomp_notif_resp *response = NULL;
    if (!failed && syscall(SYS_seccomp, SECCOMP_GET_NOTIF_SIZES, 0, &sizes)) failed = 1;
    if (!failed) {
        request = calloc(1, sizes.seccomp_notif);
        response = calloc(1, sizes.seccomp_notif_resp);
        if (!request || !response) failed = 1;
    }
    while (!failed && !stopping && !root_done) {
        int observed;
        pid_t reaped;
        while ((reaped = waitpid(-1, &observed, WNOHANG | __WALL)) > 0)
            if (reaped == child) { status = observed; root_done = 1; }
        if (root_done) break;
        struct pollfd event = {.fd = listener, .events = POLLIN};
        int ready = poll(&event, 1, 100);
        if (ready < 0 && errno == EINTR) continue;
        if (ready < 0) { failed = 1; break; }
        if (!ready || !(event.revents & POLLIN)) continue;
        memset(request, 0, sizes.seccomp_notif);
        /* A caller can die between poll and RECV. Bound that wait even if its
         * SIGCHLD arrived just before the ioctl; this timer is broker-only. */
        alarm(1);
        int received = ioctl(listener, SECCOMP_IOCTL_NOTIF_RECV, request);
        int receive_error = errno;
        alarm(0);
        errno = receive_error;
        if (received) {
            if (errno == EINTR || errno == ENOENT) continue;
            failed = 1; break;
        }
        if (ioctl(listener, SECCOMP_IOCTL_NOTIF_ID_VALID, &request->id)) continue;
        int error = EPERM;
        if (request->data.arch == AUDIT_ARCH_X86_64 && request->data.nr == SYS_kill)
            error = signal_member(session, (pid_t)(int32_t)request->data.args[0],
                                  (int)(int32_t)request->data.args[1]);
        memset(response, 0, sizes.seccomp_notif_resp);
        response->id = request->id;
        response->error = -error;
        int sent;
        do { sent = ioctl(listener, SECCOMP_IOCTL_NOTIF_SEND, response); } while (sent && errno == EINTR);
        if (sent && errno != ENOENT) {
            failed = 1; break;
        }
    }
    /* Reap even detached process groups and double-forked children. Session
     * escape is denied, and subreaper adoption retains their ownership. */
    for (;;) {
        kill_session(session);
        int observed;
        pid_t reaped;
        while ((reaped = waitpid(-1, &observed, WNOHANG | __WALL)) > 0)
            if (reaped == child && !root_done) { status = observed; root_done = 1; }
        if (reaped < 0 && errno == ECHILD) break;
        usleep(10000);
    }
    if (listener >= 0) close(listener);
    free(request); free(response);
    if (failed) { errno = EIO; refuse("job signal supervision"); }
    if (stopping) return 128 + stopping;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

int main(int argc, char **argv) {
    int abi = syscall(SYS_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 1) refuse("Landlock is unavailable");
    uint64_t handled = (1ULL << 13) - 1;
    if (abi >= 2) handled |= 1ULL << 13; /* REFER */
    if (abi >= 3) handled |= 1ULL << 14; /* TRUNCATE */
    if (abi >= 5) handled |= 1ULL << 15; /* IOCTL_DEV */
    struct landlock_ruleset_attr ruleset = {.handled_access_fs = handled};
    int rules = syscall(SYS_landlock_create_ruleset, &ruleset, sizeof(ruleset), 0);
    if (rules < 0) refuse("create ruleset");
    int i = 1;
    int local_ipc = 0, job_signals = 0;
    while (i < argc && (!strcmp(argv[i], "--local-ipc") || !strcmp(argv[i], "--job-signals"))) {
        if (!strcmp(argv[i], "--local-ipc")) local_ipc = 1;
        else job_signals = 1;
        ++i;
    }
    for (; i < argc && strcmp(argv[i], "--") != 0; i += 2) {
        if (i + 1 >= argc || (strcmp(argv[i], "--ro") && strcmp(argv[i], "--rw"))) {
            errno = EINVAL;
            refuse("expected --ro PATH or --rw PATH before -- COMMAND");
        }
        int fd = open(argv[i + 1], O_PATH | O_CLOEXEC);
        if (fd < 0) refuse(argv[i + 1]);
        struct stat st;
        if (fstat(fd, &st)) refuse("stat admitted path");
        uint64_t read = LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_EXECUTE;
        if (S_ISDIR(st.st_mode)) read |= LANDLOCK_ACCESS_FS_READ_DIR;
        uint64_t write = handled;
        if (!S_ISDIR(st.st_mode))
            write &= LANDLOCK_ACCESS_FS_EXECUTE | LANDLOCK_ACCESS_FS_READ_FILE |
                     LANDLOCK_ACCESS_FS_WRITE_FILE | (1ULL << 14) | (1ULL << 15);
        struct landlock_path_beneath_attr path = {
            .allowed_access = !strcmp(argv[i], "--rw") ? write : read,
            .parent_fd = fd
        };
        if (syscall(SYS_landlock_add_rule, rules, LANDLOCK_RULE_PATH_BENEATH, &path, 0))
            refuse("admit path");
        close(fd);
    }
    if (i + 1 >= argc) { errno = EINVAL; refuse("missing command"); }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) refuse("no-new-privileges");
    if (job_signals) {
        /* Keep only the ruleset while creating the trusted supervisor. */
        if ((rules > 3 && syscall(SYS_close_range, 3U, (unsigned)rules - 1, 0)) ||
            syscall(SYS_close_range, (unsigned)rules + 1, ~0U, 0)) refuse("close inherited descriptors");
        return supervise(rules, local_ipc, &argv[i + 1]);
    }
    if (syscall(SYS_landlock_restrict_self, rules, 0)) refuse("restrict filesystem");
    close(rules);
    /* No inherited descriptor may provide a second path to parent inputs. */
    if (syscall(SYS_close_range, 3U, ~0U, 0)) refuse("close inherited descriptors");
    restrict_communication(local_ipc, 0);
    execvp(argv[i + 1], &argv[i + 1]);
    refuse("execute isolated command");
}

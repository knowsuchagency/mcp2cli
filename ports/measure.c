// Linux wait4 includes pre-exec RSS. Fork from this small process, not Python.
#define _GNU_SOURCE
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static double milliseconds(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) exit(125);
    return t.tv_sec * 1000.0 + t.tv_nsec / 1e6;
}

int main(int argc, char **argv) {
    if (argc < 3) return 125;
    int metrics = atoi(argv[1]);
    pid_t parent = getpid();
    double start = milliseconds();
    pid_t pid = fork();
    if (pid < 0) return 125;
    if (pid == 0) {
        close(metrics);
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != parent) _exit(125);
        execv(argv[2], argv + 2);
        _exit(127);
    }
    struct rusage usage;
    int status;
    if (wait4(pid, &status, 0, &usage) < 0) return 125;
    double wall = milliseconds() - start;
    double cpu = (usage.ru_utime.tv_sec + usage.ru_stime.tv_sec) * 1000.0
               + (usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1000.0;
    if (dprintf(metrics, "%.6f %.6f %.6f\n", wall, cpu, usage.ru_maxrss / 1024.0) < 0) return 125;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

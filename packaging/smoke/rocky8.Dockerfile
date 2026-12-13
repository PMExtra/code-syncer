# The glibc floor (2.28) with git and OpenSSH from the OS packages (design §18.3).
FROM rockylinux/rockylinux:8
RUN dnf -y install git openssh-clients util-linux shadow-utils findutils && dnf clean all

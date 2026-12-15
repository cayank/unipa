// Copyright (c) 2013, Facebook, Inc.
// BSD-3-Clause license. See the fishhook project for the original implementation.

#ifndef UNIPA_FISHHOOK_H
#define UNIPA_FISHHOOK_H

#include <stddef.h>

struct rebinding {
    const char *name;
    void *replacement;
    void **replaced;
};

int rebind_symbols(struct rebinding rebindings[], size_t count);

#endif

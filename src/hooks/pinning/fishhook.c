// Copyright (c) 2013, Facebook, Inc.
//
// Redistribution and use in source and binary forms, with or without
// modification, are permitted provided that the following conditions are met:
// 1. Redistributions of source code must retain the above copyright notice,
//    this list of conditions and the following disclaimer.
// 2. Redistributions in binary form must reproduce the above copyright notice,
//    this list of conditions and the following disclaimer in the documentation
//    and/or other materials provided with the distribution.
//
// THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
// AND ANY EXPRESS OR IMPLIED WARRANTIES ARE DISCLAIMED.

#include "fishhook.h"

#include <mach/mach.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <mach-o/nlist.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef __LP64__
typedef struct mach_header_64 unipa_mach_header_t;
typedef struct segment_command_64 unipa_segment_command_t;
typedef struct section_64 unipa_section_t;
typedef struct nlist_64 unipa_nlist_t;
#define UNIPA_LC_SEGMENT LC_SEGMENT_64
#else
typedef struct mach_header unipa_mach_header_t;
typedef struct segment_command unipa_segment_command_t;
typedef struct section unipa_section_t;
typedef struct nlist unipa_nlist_t;
#define UNIPA_LC_SEGMENT LC_SEGMENT
#endif

#ifndef SEG_DATA_CONST
#define SEG_DATA_CONST "__DATA_CONST"
#endif

typedef struct unipa_rebindings_entry {
    struct rebinding *items;
    size_t count;
    struct unipa_rebindings_entry *next;
} unipa_rebindings_entry;

static unipa_rebindings_entry *unipa_rebindings;

static int unipa_prepend_rebindings(const struct rebinding *items, size_t count) {
    unipa_rebindings_entry *entry = calloc(1, sizeof(*entry));
    if (!entry) return -1;
    entry->items = malloc(sizeof(*items) * count);
    if (!entry->items) {
        free(entry);
        return -1;
    }
    memcpy(entry->items, items, sizeof(*items) * count);
    entry->count = count;
    entry->next = unipa_rebindings;
    unipa_rebindings = entry;
    return 0;
}

static void unipa_rebind_section(unipa_section_t *section, intptr_t slide,
                                 unipa_nlist_t *symbols, char *strings,
                                 uint32_t *indirect_symbols) {
    uint32_t *indices = indirect_symbols + section->reserved1;
    void **bindings = (void **)((uintptr_t)slide + section->addr);
    size_t count = section->size / sizeof(void *);

    for (size_t i = 0; i < count; i++) {
        uint32_t symbol_index = indices[i];
        if (symbol_index == INDIRECT_SYMBOL_ABS ||
            symbol_index == INDIRECT_SYMBOL_LOCAL ||
            symbol_index == (INDIRECT_SYMBOL_LOCAL | INDIRECT_SYMBOL_ABS)) {
            continue;
        }

        char *symbol_name = strings + symbols[symbol_index].n_un.n_strx;
        if (!symbol_name[0] || !symbol_name[1]) continue;

        for (unipa_rebindings_entry *entry = unipa_rebindings; entry; entry = entry->next) {
            for (size_t j = 0; j < entry->count; j++) {
                struct rebinding *rebinding = &entry->items[j];
                if (strcmp(symbol_name + 1, rebinding->name) != 0) continue;
                if (rebinding->replaced && !*rebinding->replaced && bindings[i] != rebinding->replacement) {
                    *rebinding->replaced = bindings[i];
                }
                vm_protect(mach_task_self(), (vm_address_t)bindings,
                           section->size, false,
                           VM_PROT_READ | VM_PROT_WRITE | VM_PROT_COPY);
                bindings[i] = rebinding->replacement;
                goto next_binding;
            }
        }
    next_binding:
        continue;
    }
}

static void unipa_rebind_image(const struct mach_header *header, intptr_t slide) {
    unipa_segment_command_t *linkedit = NULL;
    struct symtab_command *symtab = NULL;
    struct dysymtab_command *dysymtab = NULL;
    uintptr_t cursor = (uintptr_t)header + sizeof(unipa_mach_header_t);

    for (uint32_t i = 0; i < header->ncmds; i++) {
        unipa_segment_command_t *command = (unipa_segment_command_t *)cursor;
        if (command->cmd == UNIPA_LC_SEGMENT && strcmp(command->segname, SEG_LINKEDIT) == 0) {
            linkedit = command;
        } else if (command->cmd == LC_SYMTAB) {
            symtab = (struct symtab_command *)command;
        } else if (command->cmd == LC_DYSYMTAB) {
            dysymtab = (struct dysymtab_command *)command;
        }
        cursor += command->cmdsize;
    }
    if (!linkedit || !symtab || !dysymtab || !dysymtab->nindirectsyms) return;

    uintptr_t base = (uintptr_t)slide + linkedit->vmaddr - linkedit->fileoff;
    unipa_nlist_t *symbols = (unipa_nlist_t *)(base + symtab->symoff);
    char *strings = (char *)(base + symtab->stroff);
    uint32_t *indirect_symbols = (uint32_t *)(base + dysymtab->indirectsymoff);

    cursor = (uintptr_t)header + sizeof(unipa_mach_header_t);
    for (uint32_t i = 0; i < header->ncmds; i++) {
        unipa_segment_command_t *command = (unipa_segment_command_t *)cursor;
        if (command->cmd == UNIPA_LC_SEGMENT &&
            (strcmp(command->segname, SEG_DATA) == 0 || strcmp(command->segname, SEG_DATA_CONST) == 0)) {
            unipa_section_t *sections = (unipa_section_t *)(cursor + sizeof(unipa_segment_command_t));
            for (uint32_t j = 0; j < command->nsects; j++) {
                uint32_t type = sections[j].flags & SECTION_TYPE;
                if (type == S_LAZY_SYMBOL_POINTERS || type == S_NON_LAZY_SYMBOL_POINTERS) {
                    unipa_rebind_section(&sections[j], slide, symbols, strings, indirect_symbols);
                }
            }
        }
        cursor += command->cmdsize;
    }
}

static void unipa_rebind_added_image(const struct mach_header *header, intptr_t slide) {
    unipa_rebind_image(header, slide);
}

int rebind_symbols(struct rebinding rebindings[], size_t count) {
    if (unipa_prepend_rebindings(rebindings, count) != 0) return -1;
    if (!unipa_rebindings->next) {
        _dyld_register_func_for_add_image(unipa_rebind_added_image);
    } else {
        for (uint32_t i = 0; i < _dyld_image_count(); i++) {
            unipa_rebind_image(_dyld_get_image_header(i), _dyld_get_image_vmaddr_slide(i));
        }
    }
    return 0;
}

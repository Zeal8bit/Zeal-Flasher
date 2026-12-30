/**
 * SPDX-FileCopyrightText: 2025-2026 Zeal 8-bit Computer <contact@zeal8bit.com>
 *
 * SPDX-License-Identifier: CC0-1.0
 */

#include <stdio.h>
#include <string.h>
#include <stdint.h>

#include "zos_errors.h"
#include "zos_vfs.h"
#include "zos_sys.h"

#define ID_SST39SF010A  0xB5
#define ID_SST39SF020A  0xB6
#define ID_SST39SF040A  0xB7

#define TEXT_CONTROLLER     0

static char print_buffer[512];

#define print_format(fmt, ...) do {   \
    sprintf(print_buffer, fmt, __VA_ARGS__);        \
    print_string(print_buffer);             \
} while(0)

extern void sleep_ms(uint16_t ms);
extern uint8_t get_page2(void);
extern uint8_t nor_flash_blank(void);
extern uint8_t nor_flash_verify(uint16_t size);
extern void nor_flash_erase_chip(void);
extern uint8_t nor_flash_get_id(void);
extern uint8_t nor_flash_write_byte(uint8_t byte, uint8_t bank, uint16_t offset);

extern void crc32_reset(void);
extern void crc32_update(void* data, uint16_t size);
extern uint32_t crc32_checksum(void);

__sfr __at(0xf0) mmu_page0;
__sfr __at(0xf2) mmu_page2;

__sfr __at(0x8e) zvb_dev;
__sfr __at(0xa0) txt_print;
__sfr __at(0xa9) txt_ctrl;


static void print_string(const char* str)
{
    /* Map text controller */
    zvb_dev = TEXT_CONTROLLER;
    while(*str) {
        if (*str == '\n') {
            /* Output newline */
            txt_ctrl = 1;
            str++;
        } else {
            txt_print = *str++;
        }
    }
}


static uint8_t flash_capacity_pages(void)
{
    uint8_t id;
    __critical {
        id = nor_flash_get_id();
    }
    switch (id) {
        case ID_SST39SF010A:
            print_string("Detected SST39SF010A\n");
            return 8;
        case ID_SST39SF020A:
            print_string("Detected SST39SF020A\n");
            return 16;
        case ID_SST39SF040A:
            print_string("Detected SST39SF040A\n");
            return 32;
        default:
            print_format("NOR flash id 0x%02X\n", id);
            return 0;
    }
}


#define PAGE_SIZE 0x4000U
#define STAGING ((uint8_t*) 0x8000)
#define MAX_PAGES 32

static uint8_t pages[MAX_PAGES];
static uint8_t page_count;
static uint16_t last_size;

/* Preserve decimal, octal and hex input. Reject overflow before narrowing. */
static uint8_t parse_address(const char* token, uint32_t* address)
{
    uint8_t base = 10;
    uint32_t value = 0;
    if (*token == '0') {
        base = 8;
        if (token[1] == 'x' || token[1] == 'X') {
            base = 16;
            token += 2;
        }
    }
    if (!*token) return 0;
    while (*token) {
        char c = *token++;
        uint8_t digit;
        if (c >= '0' && c <= '9') digit = c - '0';
        else if (c >= 'a' && c <= 'f') digit = c - 'a' + 10;
        else if (c >= 'A' && c <= 'F') digit = c - 'A' + 10;
        else return 0;
        if (digit >= base) return 0;
        value = value * base + digit;
        if (value >= (uint32_t)MAX_PAGES * PAGE_SIZE) return 0;
    }
    *address = value;
    return 1;
}

static uint8_t stage_file(zos_dev_t f, uint32_t available)
{
    zos_stat_t info;
    if (dstat(f, &info) != ERR_SUCCESS) {
        printf("Cannot determine file size\n");
        return 0;
    }
    uint32_t remaining = info.s_size;
    if (!remaining || remaining > available) {
        printf("Empty file or image exceeds flash capacity\n");
        return 0;
    }
    printf("Image size: %lu bytes\n", remaining);
    crc32_reset();
    while (remaining) {
        if (palloc(&pages[page_count]) != ERR_SUCCESS) {
            printf("Cannot allocate staging RAM\n");
            return 0;
        }
        mmu_page2 = pages[page_count++];
        last_size = remaining > PAGE_SIZE ? PAGE_SIZE : (uint16_t)remaining;
        uint16_t filled = 0;
        while (filled < last_size) {
            uint16_t count = last_size - filled;
            if (read(f, STAGING + filled, &count) != ERR_SUCCESS ||
                !count || count > last_size - filled) {
                printf("Read failed or premature EOF\n");
                return 0;
            }
            filled += count;
        }
        crc32_update(STAGING, last_size);
        remaining -= last_size;
    }
    uint8_t extra;
    uint16_t count = 1;
    if (read(f, &extra, &count) != ERR_SUCCESS || count) {
        printf("Expected end of file\n");
        return 0;
    }
    return 1;
}

/* Once erase starts, neither OS services nor interrupts are safe. */
static void flash_failed(const char* message)
{
    print_string(message);
    for (;;) {
        __asm__("halt");
    }
}

static void flash_file(uint8_t start, uint8_t capacity)
{
    __asm__("di");
    print_string("Erasing flash\n");
    nor_flash_erase_chip();
    /* Keep the guard interval. Some devices/emulators read as FF while
       still busy. Then require every bank to read back erased. */
    sleep_ms(260);
    for (uint8_t bank = 0; bank < capacity; bank++) {
        mmu_page0 = bank;
        if (!nor_flash_blank()) flash_failed("Erase check failed\n");
    }
    mmu_page0 = 0;
    for (uint8_t page = 0; page < page_count; page++) {
        print_format("Flashing page %d/%d...\n", page + 1, page_count);
        mmu_page2 = pages[page];
        uint16_t size = page + 1 == page_count ? last_size : PAGE_SIZE;
        for (uint16_t offset = 0; offset < size; offset++) {
            if (!nor_flash_write_byte(STAGING[offset], start + page, offset))
                flash_failed("Program timeout\n");
        }
    }
    print_string("Verifying flash\n");
    for (uint8_t page = 0; page < page_count; page++) {
        mmu_page0 = start + page;
        mmu_page2 = pages[page];
        if (!nor_flash_verify(page + 1 == page_count ? last_size : PAGE_SIZE))
            flash_failed("Flash verification failed\n");
    }
}

int main(int argc, char** argv)
{
    uint32_t address = 0;

    const zos_config_t* config = kernel_config();
    if (config->c_target != TARGET_ZEAL8BIT) {
        printf("This program can only run on Zeal 8-bit Computer\n");
        return 1;
    }

    /* Zeal OS passes the whole command line as argv[0]. */
    const char* filename = NULL;
    if (argc == 1 && argv != NULL && argv[0] != NULL) {
        filename = strtok(argv[0], " \t");
    }
    if (filename == NULL) {
        printf("Usage: flasher.bin <file_to_flash> [<address_in_flash>]\n");
        return 1;
    }

    char *addr_tok = strtok(NULL, " \t");
    if (addr_tok && (!parse_address(addr_tok, &address) || strtok(NULL, " \t"))) {
        printf("Invalid flash address or extra argument\n");
        return 1;
    }
    if (address % PAGE_SIZE) {
        printf("Error: flash address must be aligned to 16KB boundary\n");
        return 1;
    }
    uint8_t capacity = flash_capacity_pages();
    uint32_t limit = (uint32_t)capacity * PAGE_SIZE;
    if (!capacity || address >= limit) {
        printf("Unsupported chip or address out of range\n");
        return 1;
    }

    printf("File to flash: %s\nNOR flash address: %lx\n", filename, address);

    zos_dev_t f = open(filename, O_RDONLY);
    if (f < 0) {
        printf("Failed to open %s, error %d\n", filename, -f);
        return -f;
    }

    uint8_t saved = get_page2();
    uint8_t staged = stage_file(f, limit - address);
    mmu_page2 = saved;
    if (close(f) != ERR_SUCCESS || !staged) {
        while (page_count) pfree(pages[--page_count]);
        printf("Aborted before erase\n");
        return 1;
    }
    printf("File read successfully, CRC32: %llx\n", crc32_checksum());
    flash_file(address / PAGE_SIZE, capacity);
    print_string("Success!\nRebooting...\n");
    sleep_ms(2000);

    /* Map ROM at 0x0000 before resetting */
    mmu_page0 = 0x00;
    __asm__ ("rst 0\n");
    return 0;
}

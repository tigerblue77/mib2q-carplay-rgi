"""Build small QNX6 images for host tests, so that they need neither QNX nor firmware."""
import stat
import struct

from .qnx6 import (BOOT_BLOCKS, HOLE, INODE, MAGIC, NODE, SHORT_NAME_MAX, SUPERBLOCK,
                   SUPERBLOCK_AREA, crc32_be)

DIR, FILE, LINK = stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK


def image(tree, block_size=1024, blocks=2048, serial=10, spare_inodes=32):
    """`tree` maps absolute paths to (mode, data). Parents are created as 0755 directories."""
    nodes = {"/": (DIR | 0o755, b"")}
    for path in sorted(tree):
        parts = path.strip("/").split("/")
        for depth in range(1, len(parts)):
            nodes.setdefault("/" + "/".join(parts[:depth]), (DIR | 0o755, b""))
        nodes[path] = tree[path]
    numbers = {path: index for index, path in enumerate(sorted(nodes), 1)}
    data = bytearray(blocks * block_size)
    used = 0
    per_block = block_size // 4

    def allocate(content):
        nonlocal used
        if used == blocks:
            raise ValueError("test image is full")
        data[used * block_size:used * block_size + len(content)] = content
        used += 1
        return used - 1

    def store(content):
        pointers = [HOLE if not any(content[at:at + block_size]) else allocate(content[at:at + block_size])
                    for at in range(0, len(content), block_size)]
        levels = 0
        while len(pointers) > 16:
            pointers += [HOLE] * (-len(pointers) % per_block)
            pointers = [allocate(struct.pack(f"<{per_block}I", *pointers[at:at + per_block]))
                        for at in range(0, len(pointers), per_block)]
            levels += 1
        return pointers + [HOLE] * (16 - len(pointers)), levels

    long_names = bytearray()

    def entry(number, name):
        name = name.encode()
        if len(name) <= SHORT_NAME_MAX:
            return struct.pack("<IB27s", number, len(name), name)
        index = len(long_names) // block_size
        long_names.extend(struct.pack("<H", len(name)) + name.ljust(block_size - 2, b"\0"))
        return struct.pack("<IB3xII16x", number, 0xff, index, crc32_be(name))

    table = bytearray((len(nodes) + spare_inodes) * INODE.size)
    for path, number in numbers.items():
        mode, content = nodes[path]
        if stat.S_ISDIR(mode):
            parent = numbers[path.rsplit("/", 1)[0] or "/"]
            content = entry(number, ".") + entry(parent, "..")
            prefix = path.rstrip("/") + "/"
            for child, index in numbers.items():
                if child != "/" and child.startswith(prefix) and "/" not in child[len(prefix):]:
                    content += entry(index, child[len(prefix):])
        pointers, levels = store(content)
        INODE.pack_into(table, (number - 1) * INODE.size, len(content), 0, 0, 1, 1, 1, 1, mode, 0,
                        *pointers, levels, 1 if stat.S_ISDIR(mode) else 3)
    roots = [(bytes(table), "inodes"), (None, "bitmap"), (bytes(long_names), "names")]
    packed = []
    for content, _ in roots:
        if content is None:              # reserve the bitmap; filled in below
            bitmap_blocks = -(-blocks // (8 * block_size))
            first = used
            for _ in range(bitmap_blocks):
                allocate(b"\xff")
            packed.append(NODE.pack(-(-blocks // 8), *range(first, used), *[HOLE] * (16 - bitmap_blocks), 0, 0))
        else:
            pointers, levels = store(content)
            packed.append(NODE.pack(len(content), *pointers, levels, 0))
    bitmap = bytearray(blocks // 8)
    for block in range(used):
        bitmap[block // 8] |= 1 << block % 8
    data[first * block_size:first * block_size + len(bitmap)] = bitmap
    packed.append(NODE.pack(0, *[HOLE] * 16, 0, 0))

    def superblock(number):
        body = SUPERBLOCK.pack(MAGIC, 0, number, 1, 1, 0, 4, 3, b"mhi2q-lab-test!!", block_size,
                               len(table) // INODE.size, spare_inodes, blocks, blocks - used, blocks)
        body = (body + b"".join(packed)).ljust(512, b"\0")
        return (body[:4] + struct.pack("<I", crc32_be(body[8:])) + body[8:]).ljust(SUPERBLOCK_AREA, b"\0")

    return bytes(BOOT_BLOCKS) + superblock(serial) + bytes(data) + superblock(serial - 1)

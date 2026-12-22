"""Генератор модов для Gravity Rush на PS Vita и Vita3K."""
import argparse
import hashlib
import json
import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
PATCHES = ROOT / "patches_vita"


class Game(NamedTuple):
    title: str
    version: str
    nid: int
    data_base: int
    auth: int

# Only for --game opt
GAMES = {
    "us": Game("PCSA00011", "1.00", 0x25A64516, 0x81526000, 0x210000101CC2000B),
    "eu": Game("PCSF00024", "1.00", 0x25A64516, 0x81526000, 0x210000101CCC0018),
    "jp100": Game("PCSC00002", "1.00", 0xF712654C, 0x81515000, 0x210000101CC60002),
    "jp102": Game("PCSC00002", "1.02", 0xA8DD1E84, 0x81526000, 0x210000101CC60002),
}


class Change(NamedTuple):
    mod: str
    offset: int
    old: bytes
    new: bytes
    plugin_import: str = ""


def catalog():
    mods = {}
    for path in sorted(PATCHES.glob("*.json")):
        if not re.fullmatch(r"[a-z0-9_-]+", path.stem):
            raise ValueError(f"Недопустимое имя файла {path.name}")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            for field in ("description", "name", "version"):
                if not isinstance(data[field], str) or not data[field].strip():
                    raise ValueError(f"Пустое поле {field}")
            if not isinstance(data["patches"], dict) or not data["patches"]:
                raise ValueError("Нет правок")
            options = data.get("options", {})
            data["settings"] = {}
            for key, option in options.items():
                choices = option["choices"]
                if not re.fullmatch(r"[a-z0-9_-]+", key) or option["default"] not in choices:
                    raise ValueError(f"Проверьте опцию {key} и ее значение по умолчанию")
                for value in choices:
                    if not re.fullmatch(r"[a-z0-9_-]+", value):
                        raise ValueError(f"Недопустимое значение {key}={value}")
                data["settings"][key] = option["default"]
            for entries in data["patches"].values():
                for item in entries:
                    for key, value in item.get("when", {}).items():
                        if key not in options or value not in options[key]["choices"]:
                            raise ValueError(f"Неизвестное условие {key}={value}")
                    if "option" in item:
                        key = item["option"]
                        variants = item["replacement"]
                        if key not in options or not isinstance(variants, dict) or variants.keys() != options[key]["choices"].keys():
                            raise ValueError(f"Проверьте варианты правки {item['offset']} для опции {key}")
            mods[path.stem] = data
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path.name} — {exc}") from exc
    if not mods:
        raise ValueError(f"В папке {PATCHES} нет модов")
    return mods


def select_mods(mods, choices):
    ids = list(mods)
    if not choices:
        if len(ids) == 1:
            return ids
        raise ValueError("Укажите моды через -m или запустите скрипт без параметров")
    selected = []
    for token in re.split(r"[\s,]+", " ".join(choices).strip()):
        if token.isdigit() and 1 <= int(token) <= len(ids):
            token = ids[int(token) - 1]
        if token not in mods:
            raise ValueError(f"Неизвестный мод «{token}». Список доступен через --list")
        if token not in selected:
            selected.append(token)
    return selected


def configure(mods, selected, overrides, interactive=False):
    supplied = {}
    for arg in overrides:
        name, sep, value = arg.partition("=")
        mod, _, key = name.partition(".")
        if not sep or mod not in selected or key not in mods[mod]["settings"]:
            raise ValueError(f"Нет опции «{name}» у выбранных модов")
        if name in supplied:
            raise ValueError(f"Опция {name} указана дважды")
        supplied[name] = value
    for mod in selected:
        data = mods[mod]
        for key, option in data.get("options", {}).items():
            name = f"{mod}.{key}"
            choices = option["choices"]
            value = supplied.get(name, option["default"])
            if interactive and name not in supplied:
                print(f"\n{data['name']} — {option['label']}")
                for i, choice in enumerate(choices.values(), 1):
                    print(f"{i}  {choice['label']}")
                default = list(choices).index(value) + 1
                answer = input(f"Вариант [{default}] > ").strip()
                if answer:
                    if not answer.isdecimal() or not 1 <= int(answer) <= len(choices):
                        raise ValueError(f"Выберите вариант от 1 до {len(choices)}")
                    value = list(choices)[int(answer) - 1]
            if value not in choices:
                raise ValueError(f"Для {name} доступны {', '.join(choices)}")
            data["settings"][key] = value


def supported_games(mods, selected):
    games = {}
    for key, game in GAMES.items():
        if all(f"0x{game.nid:08X}" in mods[mod]["patches"] for mod in selected):
            games[key] = game
    if not games:
        raise ValueError("У выбранных модов нет общего издания игры")
    return games


def changes_for(game, mods, selected, mode="eboot"):
    result = []
    for mod in selected:
        entries = mods[mod]["patches"].get(f"0x{game.nid:08X}")
        if not entries:
            raise ValueError(f"{mod} не поддерживает {game.title} {game.version}")
        for item in entries:
            if "formats" in item and mode not in item["formats"]:
                continue
            if any(mods[mod]["settings"][k] != v for k, v in item.get("when", {}).items()):
                continue
            offset = int(item["offset"], 0)
            old = bytes.fromhex(item["original"])
            replacement = item["replacement"]
            if "option" in item:
                choice = mods[mod]["settings"][item["option"]]
                replacement = replacement[choice]
                if replacement is None:
                    continue
            new = bytes.fromhex(replacement)
            if not old or len(old) != len(new) or old == new:
                raise ValueError(f"Проверьте размер и содержимое правки {mod} по адресу {offset:#x}")
            if offset < 0 or offset + len(old) > 0xFFFFFFFF:
                raise ValueError(f"Ошибка смещения в {mod}")
            symbol = item.get("plugin_import", "") if mode == "suprx" else ""
            if symbol and (symbol not in CTRL_FUNCTIONS or offset % 4 or len(new) != 12):
                raise ValueError(f"{mod} — неверный переход к {symbol}")
            result.append(Change(mod, offset, old, new, symbol))
    result.sort(key=lambda c: c.offset)
    for first, second in zip(result, result[1:]):
        if first.offset + len(first.old) > second.offset:
            raise ValueError(f"Конфликт {first.mod} и {second.mod} в {game.title} по адресу {second.offset:#x}")
    return result


def make_xml(plan, mods, selected):
    root = ET.Element("Patch")
    for game, changes in plan.items():
        group = ET.SubElement(root, "TitleID")
        ET.SubElement(group, "ID").text = game.title
        for mod in selected:
            data = mods[mod]
            name = data["name"]
            notes = [data.get("note", "")]
            for key, value in data["settings"].items():
                option = data["options"][key]
                choice = option["choices"][value]
                if option.get("include_in_xml_name"):
                    name += " — " + choice["label"]
                notes.append(choice.get("note", ""))
            meta = ET.SubElement(root, "Metadata", Title="Gravity Rush", Name=name)
            meta.set("Author", data.get("author", ""))
            meta.set("Note", " ".join(filter(None, notes)))
            meta.set("PatchVer", data["version"])
            meta.set("AppVer", game.version)
            meta.set("AppElf", "eboot.bin")
            meta.set("NID", f"0x{game.nid:08X}")
            lines = ET.SubElement(meta, "PatchList")
            for change in changes:
                if change.mod == mod:
                    value = "0x" + change.new.hex().upper()
                    ET.SubElement(lines, "Line", Type="bytes", Address=f"0x{change.offset:X}", Value=value)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


class VitaModule:
    """Emit the ARM instructions and module records needed by this game."""

    def __init__(self):
        self.text = bytearray()
        self.symbols = {}
        self.branches = []
        self.pointers = []

    def mark(self, name):
        self.symbols[name] = len(self.text)

    def words(self, *values):
        self.text.extend(struct.pack(f"<{len(values)}I", *values))

    def block(self, name, data):
        self.mark(name)
        self.text.extend(data)
        self.text.extend(bytes(-len(data) % 4))

    def pointer(self, symbol):
        self.pointers.append((len(self.text), symbol))
        self.words(0)

    def address(self, reg, label):
        # LDR from the literal at PC+8, then branch over it.
        self.words(0xE59F0000 | reg << 12, 0xEA000000)
        self.pointer(label)

    def constant(self, reg, value):
        # ARMv7 MOVW and optional MOVT, with the immediate split into 4+12 bits.
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError(f"Недопустимая константа ARM {value}")
        for op, half in ((0xE3000000, value & 0xFFFF), (0xE3400000, value >> 16)):
            if half or op == 0xE3000000:
                self.words(op | ((half & 0xF000) << 4) | (reg << 12) | (half & 0xFFF))

    def branch(self, label, cond="always"):
        op = {"eq": 0x0A, "ne": 0x1A, "hi": 0x8A, "lt": 0xBA, "always": 0xEA, "call": 0xEB}
        self.branches.append((len(self.text), label, op[cond]))
        self.words(0)

    def link(self, data_base):
        for pos, name, op in self.branches:
            delta = self.symbols[name] - pos - 8
            if delta % 4 or not -(1 << 25) <= delta < (1 << 25):
                raise ValueError("Недопустимое расстояние перехода ARM")
            struct.pack_into("<I", self.text, pos, (op << 24) | ((delta // 4) & 0xFFFFFF))
        rel = bytearray()
        for pos, name in self.pointers:
            # SCE long relocation, R_ARM_ABS32. Only state lives in segment 1.
            segment = int(name == "state")
            offset = 0 if segment else self.symbols[name]
            base = data_base if segment else 0x81000000
            struct.pack_into("<I", self.text, pos, base + offset)
            rel.extend(struct.pack("<III", 0x200 | segment << 4, offset, pos))
        return rel


# Library NIDs and function NIDs used by the user-mode plugin.
IMPORTS = {
    "SceModulemgr": (0xEAED1616, {"sceKernelGetModuleInfo": 0x36585DAF}),
    "taihen": (0x203D1A28, {
        "taiInjectRelease": 0x21A4C8A6,
        "taiGetModuleInfo": 0xA5899384,
        "taiInjectDataForUser": 0xCE25B9BC,
    }),
}


CTRL_FUNCTIONS = {"sceCtrlReadBufferPositive2": 0xC4226A3E}


def emit_plugin_code(arm, groups, imports):
    emit, jump, mov = arm.words, arm.branch, arm.constant
    for _, functions in imports.values():
        for name in functions:
            # Import slots resolved by the module loader.
            arm.mark(name)
            emit(0xE3E00000, 0xE12FFF1E, 0xE1A00000, 0)

    # r4 = state, r6 = module ID, r7 = NID, r8/r9 = code base and size.
    # Stack locals are tai_module_info_t (56) and SceKernelModuleInfo (440).
    arm.mark("start")
    emit(0xE92D5FF0, 0xE24DDC02)  # push r4-r12,lr / reserve 512 bytes
    arm.address(4, "state")
    emit(0xE5940000, 0xE3500000)  # already active
    jump("resident", "ne")
    mov(2, 56)
    emit(0xE58D2000, 0xE1A0100D)  # r0 is zero (main module), r1 = sp
    jump("taiGetModuleInfo", "call")
    emit(0xE3500000)
    jump("skip", "lt")
    emit(0xE59D6004, 0xE59D7008)
    mov(2, 440)
    emit(0xE58D2038, 0xE28D1038, 0xE1A00006)
    jump("sceKernelGetModuleInfo", "call")
    emit(0xE3500000)
    jump("skip", "lt")
    emit(0xE59D8194, 0xE59D9198, 0xE59DA1AC)  # segments[0].vaddr, memsz, segments[1].vaddr
    mov(0, 0x81000000)
    emit(0xE1580000)
    jump("skip", "ne")
    for game in groups:
        mov(0, game.nid)
        emit(0xE1570000)
        jump(game.nid, "eq")
    jump("skip")

    for game, changes in groups.items():
        arm.mark(game.nid)
        mov(0, game.data_base)
        emit(0xE15A0000)
        jump("skip", "ne")
        mov(0, max(c.offset + len(c.old) for c in changes))
        emit(0xE1500009)
        jump("skip", "hi")
        # Validate all original ranges before applying any change.
        for c in changes:
            mov(0, c.offset)
            emit(0xE0880000)  # r0 = code + offset
            arm.address(1, ("old", game.nid, c.offset))
            mov(2, len(c.old))
            label = ("compare", game.nid, c.offset)
            arm.mark(label)
            emit(0xE4D03001, 0xE4D1C001, 0xE153000C)  # compare bytes and advance pointers
            jump("skip", "ne")
            emit(0xE2522001)
            jump(label, "ne")

        # Reuse the stack for tai_offset_args_t (size, module, segment, offset,
        # thumb, source pointer, byte count).
        mov(0, 28)
        mov(1, 0)
        emit(0xE58D0000, 0xE58D6004, 0xE58D1008, 0xE58D1010)
        for c in changes:
            mov(0, c.offset)
            arm.address(1, ("new", game.nid, c.offset))
            mov(2, len(c.new))
            emit(0xE58D000C, 0xE58D1014, 0xE58D2018, 0xE1A0000D)
            jump("taiInjectDataForUser", "call")
            emit(0xE3500000)
            jump("rollback", "lt")
            emit(0xE5941000, 0xE2811001, 0xE7840101, 0xE5841000)  # save handle
        jump("resident")

    arm.mark("rollback")
    jump("stop", "call")
    emit(0xE3500000)
    jump("resident", "ne")  # keep any unreleased handles
    arm.mark("skip")
    mov(0, 1)
    jump("return")
    arm.mark("resident")
    mov(0, 0)
    arm.mark("return")
    emit(0xE28DDC02, 0xE8BD9FF0)

    arm.mark("stop")
    emit(0xE92D4070)  # push r4-r6,lr
    arm.address(4, "state")
    arm.mark("undo")
    emit(0xE5945000, 0xE3550000)
    jump("released", "eq")
    emit(0xE7940105)  # handle = state[count]
    jump("taiInjectRelease", "call")
    emit(0xE3500000)
    jump("release_failed", "lt")
    emit(0xE2455001, 0xE5845000)
    jump("undo")
    arm.mark("release_failed")
    mov(0, 1)
    emit(0xE8BD8070)
    arm.mark("released")
    mov(0, 0)
    emit(0xE8BD8070)
    for game, changes in groups.items():
        for c in changes:
            arm.block(("old", game.nid, c.offset), c.old)
            label = ("new", game.nid, c.offset)
            if c.plugin_import:
                # The loader relocates this pointer to the plugin's own ARM import.
                arm.mark(label)
                arm.words(0xE51FF004)  # ldr pc, [pc, #-4]
                arm.pointer(c.plugin_import)
                arm.words(0xE1A00000)
            else:
                arm.block(label, c.new)


def emit_module_info(arm, imports):
    # SceModuleInfo, module entry points and the mandatory module-info export.
    arm.mark("module")
    arm.words(0x01000000)
    arm.text.extend(b"GravityRushMods".ljust(27, b"\0") + b"\x06")
    arm.words(0, 0, 0, 0, 0, 0, 0, 0, 0)
    arm.words(arm.symbols["start"], arm.symbols["stop"], 0, 0, 0, 0)
    arm.mark("exports")
    arm.words(32, 0x28000, 1, 0, 0, 0)
    arm.pointer("export_ids")
    arm.pointer("export_addresses")
    arm.mark("export_ids")
    arm.words(0x935CD196, 0x79F8E492, 0x6C2224BA)
    arm.mark("export_addresses")
    for name in ("start", "stop", "module"):
        arm.pointer(name)

    arm.mark("imports")
    for lib, (nid, functions) in imports.items():
        arm.words(0x10034, len(functions) << 16, 0, 0, nid)
        arm.pointer(lib)
        arm.words(0)
        arm.pointer(("ids", lib))
        arm.pointer(("addresses", lib))
        arm.words(0, 0, 0, 0)
    start = arm.symbols["exports"]
    bounds = (start, start + 32, arm.symbols["imports"], len(arm.text))
    struct.pack_into("<4I", arm.text, arm.symbols["module"] + 36, *bounds)
    for lib in imports:
        arm.block(lib, lib.encode("ascii") + b"\0")
    for lib, (_, functions) in imports.items():
        arm.mark(("ids", lib))
        arm.words(*functions.values())
    for lib, (_, functions) in imports.items():
        arm.mark(("addresses", lib))
        for name in functions:
            arm.pointer(name)


def pack_suprx(arm, max_changes):
    """Package a relocatable ARM ELF in the uncompressed Vita homebrew SELF format."""
    text_size = len(arm.text)
    entry = arm.symbols["module"]
    code_base = 0x81000000
    data_base = code_base + ((text_size + 0xFFFF) & ~0xFFFF)
    rel = arm.link(data_base)
    state_pos = (0x1000 + text_size + 0xFFF) & ~0xFFF
    state_size = 4 * (max_changes + 1)
    # The second segment holds the number of active changes and their handles.
    code = (1, 0x1000, code_base, code_base, text_size, text_size, 5, 0x1000)
    state = (1, state_pos, data_base, data_base, 4, state_size, 6, 0x1000)
    reloc = (0x60000000, state_pos + 16, 0, 0, len(rel), 0, 0, 16)
    segments = (code, state, reloc)
    phdr = b"".join(struct.pack("<8I", *seg) for seg in segments)
    elf = bytearray(reloc[1] + len(rel))
    ident = b"\x7fELF\x01\x01\x01"
    header = (ident, 0xFE04, 40, 1, entry, 52, 0, 0x05000400, 52, 32, 3, 0, 0, 0)
    struct.pack_into("<16sHH5I6H", elf, 0, *header)
    elf[52:52 + len(phdr)] = phdr
    elf[code[1]:code[1] + text_size] = arm.text
    elf[reloc[1]:] = rel
    # Match the module ID convention of VitaSDK's vita-make-fself.
    digest = hashlib.sha256(elf).digest()
    nid = hashlib.sha256(digest).digest()[:4][::-1]
    pos = code[1] + entry + 52
    elf[pos:pos + 4] = nid

    hdr = bytearray(0x1000)
    struct.pack_into("<4sIHHI", hdr, 0, b"SCE\0", 3, 0xC0, 1, 0x600)
    struct.pack_into("<4Q", hdr, 0x10, len(hdr), len(elf), len(hdr) + len(elf), 0)
    struct.pack_into("<9Q", hdr, 0x30, 4, 0x80, 0xA0, 0xE0, 0, 0x140, 0x1A0, 0x1B0, 0x2C0)
    struct.pack_into("<QIIQ", hdr, 0x80, 0x2F00000000000001, 0, 8, 0x1000000000000)
    hdr[0xA0:0xD4] = elf[:52]
    struct.pack_into("<I", hdr, 0xA0 + 36, 0x05000000)
    hdr[0xE0:0x140] = phdr
    for i, seg in enumerate(segments):
        struct.pack_into("<4Q", hdr, 0x140 + i * 32, len(hdr) + seg[1], seg[4], 1, 2)
    struct.pack_into("<4I", hdr, 0x1A0, 1, 0, 16, 0)
    struct.pack_into("<3I", hdr, 0x1B0, 4, 0x50, 1)
    hdr[0x1C0:0x1D4] = bytes.fromhex("627CB1808AB938E32C8C091708726A579E2586E4")
    hdr[0x1D4:0x1F4] = hashlib.sha256(elf).digest()
    struct.pack_into("<3I", hdr, 0x200, 5, 0x110, 1)
    struct.pack_into("<5I", hdr, 0x310, 6, 0x110, 1, 0, 1)
    struct.pack_into("<2I", hdr, 0x420, 7, 0x50)
    return bytes(hdr + elf)


def make_plugin(plan):
    # US and Europe have the same executable module and share one code path.
    groups = {}
    seen = {}
    for game, changes in plan.items():
        if game.nid in seen:
            if changes != seen[game.nid]:
                raise ValueError(f"Разные правки для NID 0x{game.nid:08X}")
            continue
        seen[game.nid] = changes
        # Install the controller import and handlers before their call sites.
        # On unload taiHEN releases these changes in reverse order.
        first_import = next((c.offset for c in changes if c.plugin_import), None)
        if first_import is None:
            groups[game] = changes
        else:
            groups[game] = sorted(changes, key=lambda c: c.offset < first_import)
    imports = IMPORTS.copy()
    if any(c.plugin_import for changes in groups.values() for c in changes):
        imports["SceCtrl"] = (0xD197E3C7, CTRL_FUNCTIONS)
    arm = VitaModule()
    emit_plugin_code(arm, groups, imports)
    emit_module_info(arm, imports)
    return pack_suprx(arm, max(map(len, groups.values())))


def parse_self(data):
    if len(data) < 0x100 or data[:4] != b"SCE\0":
        raise ValueError("Нужен распакованный eboot.bin в формате SELF из cache/decrypted_selfs Vita3K")
    auth_pos, elf, ph, _, si = struct.unpack_from("<5Q", data, 0x38)
    if max(auth_pos, elf, ph, si) + 64 > len(data):
        raise ValueError("Поврежден заголовок SELF")
    if data[elf:elf + 6] != b"\x7fELF\x01\x01" or data[elf + 16:elf + 20] != b"\x00\xfe\x28\x00":
        raise ValueError("Ожидался файл Gravity Rush для PS Vita")
    base, size, compression, encryption = struct.unpack_from("<4Q", data, si)
    if compression != 1 or encryption != 2:
        raise ValueError("Нужен распакованный SELF из cache/decrypted_selfs Vita3K")
    entry = struct.unpack_from("<I", data, elf + 24)[0]
    if base < 0x100 or base + size > len(data) or entry + 56 > size:
        raise ValueError("Сегмент кода выходит за границы файла")
    code = struct.unpack_from("<I", data, ph + 8)[0]
    db = struct.unpack_from("<I", data, ph + 40)[0]
    nid = struct.unpack_from("<I", data, base + entry + 52)[0]
    auth = struct.unpack_from("<Q", data, auth_pos)[0]
    for key, game in GAMES.items():
        if (nid, auth, code, db) == (game.nid, game.auth, 0x81000000, game.data_base):
            return key, base, size
    raise ValueError(f"Неизвестное издание или версия игры с NID 0x{nid:08X}")


def make_eboot(data, base, size, changes):
    result = bytearray(data)
    for change in changes:
        pos = base + change.offset
        end = pos + len(change.old)
        if end > base + size or data[pos:end] != change.old:
            why = "уже применен" if data[pos:end] == change.new else "исходные байты отличаются"
            raise ValueError(f"{change.mod} по адресу {change.offset:#x} — {why}")
        result[pos:end] = change.new
    return bytes(result)


def menu(mods, args):
    print("Gravity Rush  /  PS Vita\n")
    show_mods(mods)
    default = " [1]" if len(mods) == 1 else ""
    choice = input("Номера модов через запятую" + default + " > ").strip()
    args.mod = [choice] if choice else None
    selected = select_mods(mods, args.mod)
    configure(mods, selected, args.option, interactive=True)
    print("\n1  Vita3K — patchlist.xml\n2  PS Vita — GravityRushMods.suprx\n3  Копия eboot.bin")
    args.mode = {"1": "xml", "2": "suprx", "3": "eboot"}.get(input("Формат > ").strip())
    if not args.mode:
        raise ValueError("Выберите формат от 1 до 3")
    if args.mode == "eboot":
        args.input = Path(input("Путь к исходному eboot.bin > ").strip().strip('"'))
    elif args.mode == "xml":
        games = supported_games(mods, selected)
        regions = {"us": "США", "eu": "Европа", "jp100": "Япония", "jp102": "Япония"}
        print("\n1  Все поддерживаемые издания")
        for i, (key, game) in enumerate(games.items(), 2):
            print(f"{i}  {regions[key]} {game.version}")
        index = input("Издание [1] > ").strip() or "1"
        if not index.isdecimal() or not 1 <= int(index) <= len(games) + 1:
            raise ValueError(f"Выберите издание от 1 до {len(games) + 1}")
        args.game = ("all", *games)[int(index) - 1]
    return selected


def show_mods(mods):
    for number, mod in enumerate(mods.values(), 1):
        print(f"{number}  {mod['name']}")


def save(path, payload, source):
    if source and (source.resolve() == path.resolve() or (path.exists() and source.samefile(path))):
        raise ValueError("Выходной путь совпадает с исходным файлом. Укажите другую папку через -o")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as f:
            f.write(payload)
    except FileExistsError:
        if path.read_bytes() != payload:
            raise ValueError(f"В {path} уже есть другой файл. Укажите новую папку через -o") from None
    print(path.resolve())


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("mode", choices=["xml", "suprx", "eboot"], nargs="?")
    cli.add_argument("input", type=Path, nargs="?", help="Оригинальный eboot.bin для режима eboot (поддерживает только расшифрованные SELF)")
    cli.add_argument("--list", action="store_true", help="Список модов")
    cli.add_argument("-m", "--mod", action="append", help="Имя или номер мода, можно указать несколько через запятую")
    cli.add_argument("--option", action="append", default=[], metavar="MOD.KEY=VALUE", help="Опция мода, например ps4_controls.steering=hybrid. Можно указать несколько раз")
    cli.add_argument("-g", "--game", choices=["all", *GAMES], default="all", help="Регион игры для Vita3K XML")
    cli.add_argument("-o", "--output", type=Path, help="Папка результата")
    args = cli.parse_args()
    mods = catalog()
    if args.list:
        show_mods(mods)
        for mod, data in mods.items():
            for key, option in data.get("options", {}).items():
                print(f"--option {mod}.{key}={option['default']}  ({', '.join(option['choices'])})")
        return
    if args.mode:
        selected = select_mods(mods, args.mod)
        configure(mods, selected, args.option)
    else:
        selected = menu(mods, args)
    dest = args.output or ROOT / "output" / "+".join(selected)
    if not args.output:
        for mod in selected:
            for key, value in mods[mod]["settings"].items():
                dest /= f"{key}-{value}"
    if args.mode != "xml" and args.game != "all":
        cli.error("--game используется только для XML. В других режимах версия определяется автоматически")
    if args.mode == "eboot":
        if not args.input:
            cli.error("Укажите путь к исходному eboot.bin")
        data = args.input.read_bytes()
        key, base, size = parse_self(data)
        game = GAMES[key]
        print(game.title, game.version)
        payload = make_eboot(data, base, size, changes_for(game, mods, selected, args.mode))
        if not args.output:
            dest /= f"{game.title}_{game.version}"
        save(dest / "eboot.bin", payload, args.input)
        return
    if args.input:
        cli.error("Путь к eboot.bin нужен только в режиме eboot")
    games = supported_games(mods, selected).values() if args.game == "all" else [GAMES[args.game]]
    if args.game == "all" and len(games) < len(GAMES):
        print("Поддерживаемые издания", ", ".join(f"{g.title} {g.version}" for g in games))
    plan = {game: changes_for(game, mods, selected, args.mode) for game in games}
    if args.mode == "xml":
        if args.game != "all" and not args.output:
            dest /= args.game
        save(dest / "patchlist.xml", make_xml(plan, mods, selected), None)
    else:
        save(dest / "GravityRushMods.suprx", make_plugin(plan), None)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, struct.error, OverflowError) as exc:
        sys.exit(f"Ошибка — {exc}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nОтмена")

"""Dependency-free reader for IL2CPP v31 declaration tables."""
import struct

GAME = "Assembly-CSharp"


def qualified(namespace, name):
    return f"{namespace}.{name}" if namespace else name


class Metadata31:
    """Small fixed-layout reader for the Windows build. Reads no executable instructions."""
    def __init__(self, data):
        self.data = data
        if len(data) < 256 or struct.unpack_from("<II", data) != (0xFAB11BAF, 31):
            raise ValueError("Expected a standard Unity metadata v31 file")
        self.sections = list(struct.iter_unpack("<II", data[8:256]))
        if any(off + size > len(data) for off, size in self.sections):
            raise ValueError("Invalid metadata section")
        self.strings, self.length = self.sections[2]
        # Type, method, field and image definitions. Sizes are specific to this layout.
        self.types = self.records(19, "<16i8H2I")
        self.methods = self.records(5, "<7i4H")
        self.fields = self.records(11, "<iii")
        self.images = self.records(20, "<10i")

    def records(self, section, fmt):
        off, size = self.sections[section]
        if size % struct.calcsize(fmt):
            raise ValueError(f"Unsupported v31 layout for section {section}")
        return list(struct.iter_unpack(fmt, memoryview(self.data)[off:off+size]))

    def string(self, index):
        if not 0 <= index < self.length:
            raise ValueError("Invalid name index")
        offset = self.strings + index
        end = self.data.index(0, offset, self.strings + self.length)
        return self.data[offset:end].decode("utf-8")

    @staticmethod
    def span(records, start, count):
        if not count:
            return ()
        if start < 0 or start + count > len(records):
            raise ValueError("Invalid declaration range")
        return records[start:start+count]

    def declarations(self):
        image, = (r for r in self.images if self.string(r[0]) == GAME + ".dll")
        for i, typ in enumerate(self.span(self.types, image[2], image[3]), image[2]):
            fields = self.span(self.fields, typ[8], typ[18])
            methods = self.span(self.methods, typ[9], typ[16])
            if (typ[-1] >> 24 != 2 or any(m[1] != i or m[6] >> 24 != 6 for m in methods)
                    or any(f[2] >> 24 != 4 for f in fields)):
                raise ValueError("Declaration ownership or token mismatch")
            yield dict(name=self.string(typ[0]), namespace=self.string(typ[1]), nested=typ[3] >= 0,
                       fields=[self.string(f[0]) for f in fields],
                       methods=[(self.string(m[0]), m[-1]) for m in methods])

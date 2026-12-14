"""Stub PIL.Image — any byte blob 'decodes'."""


class _StubImg:
    def convert(self, mode):
        return self


def open(fp):
    return _StubImg()


def new(mode, size, color=None):
    """Server warm-up calls Image.new(); give it something inert."""
    return _StubImg()

"""Stream Deck source selection and paged local music browsing."""
from pathlib import Path

AUDIO_SUFFIXES = {
    ".aac", ".aif", ".aiff", ".alac", ".ape", ".flac", ".m4a", ".mp3",
    ".oga", ".ogg", ".opus", ".wav", ".wv",
}
PAGE_SIZE = 10


class SourceMenu:
    def __init__(self, config):
        self.config = config
        self.view = ""
        self.folder = None
        self.root = None
        self.entries = []
        self.page = 0
        self.message = ""

    def open(self, view="sources"):
        self.view = view
        self.page = 0
        self.message = ""
        if view == "radio":
            self.entries = [
                (station["name"], station["url"])
                for station in self.config.stations.values()
            ]

    def list_folder(self, folder=None):
        root = Path(self.config.music_root).resolve(strict=True)
        folder = root if folder is None else folder.resolve(strict=True)
        if not folder.is_relative_to(root):
            raise ValueError("Folder is outside the music library")
        entries = []
        for item in folder.iterdir():
            if item.name.startswith(".") or item.is_symlink():
                continue
            if item.is_dir():
                entries.append((item.name + "/", item, True))
            elif item.suffix.lower() in AUDIO_SUFFIXES and item.is_file():
                entries.append((item.name, item, False))
        entries.sort(key=lambda entry: (not entry[2], entry[0].casefold(), entry[0]))
        return root, folder, entries

    def labels(self):
        labels = {14: "BACK"}
        if self.view == "sources":
            return {**labels, 0: "Qobuz", 1: "Radio", 2: "Files"}
        if self.view == "loading":
            return {11: "Loading"}
        start = self.page * PAGE_SIZE
        labels.update({key: entry[0] for key, entry in enumerate(self.entries[start:start + PAGE_SIZE])})
        if self.page:
            labels[10] = "PREV"
        if start + PAGE_SIZE < len(self.entries):
            labels[12] = "NEXT"
        if self.view == "files" and self.folder != self.root:
            labels[13] = "UP"
        if self.message or not self.entries:
            labels[11] = self.message or "Empty"
        return labels

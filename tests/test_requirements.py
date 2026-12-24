"""O requirements.txt travado tem que continuar de acordo com o requirements.in (docs/instalacao.md)."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_lines(path: Path) -> list[str]:
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        # A linha de "via" do lock começa com espaços; comentários e vazias não contam.
        if not raw.strip() or raw.startswith((" ", "\t", "#")):
            continue
        lines.append(raw.strip())
    return lines


def _direct_names() -> dict[str, str]:
    names = {}
    for line in _requirement_lines(ROOT / "requirements.in"):
        match = NAME.match(line)
        names[_normalize(match.group(1))] = line
    return names


class RequirementsLockTests(unittest.TestCase):
    def test_every_line_of_the_lock_is_pinned(self):
        for line in _requirement_lines(ROOT / "requirements.txt"):
            with self.subTest(line=line):
                self.assertRegex(line.split(";")[0], r"==\S+\s*$", "dependência sem versão exata no lock")

    def test_every_direct_dependency_is_in_the_lock(self):
        locked = {_normalize(NAME.match(line).group(1)) for line in _requirement_lines(ROOT / "requirements.txt")}
        for name, line in _direct_names().items():
            with self.subTest(requirement=line):
                self.assertIn(name, locked, "falta no requirements.txt: regenere o lock (docs/instalacao.md)")

    def test_platform_markers_survive_in_the_lock(self):
        lock = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        for name in ("pycaw", "comtypes"):
            self.assertRegex(lock, rf"(?m)^{name}==\S+ ; sys_platform == 'win32'$")
        self.assertRegex(lock, r"(?m)^openwakeword==\S+ ; sys_platform != 'linux'$")

    def test_direct_dependencies_have_no_version_pins_of_their_own_except_floors(self):
        # O requirements.in só traz o piso (>=) quando existe um motivo; a versão exata é do lock.
        for name, line in _direct_names().items():
            with self.subTest(requirement=line):
                self.assertNotIn("==", line.split(";")[0].split("#")[0])


def _locked_versions(path: Path) -> dict[tuple[str, str], str]:
    """(nome, marcador) -> linha travada; o mesmo pacote pode ter uma versão por versão do Python."""
    versions = {}
    for line in _requirement_lines(path):
        spec, _, marker = line.partition(";")
        name, _, version = spec.strip().partition("==")
        versions[(_normalize(name), marker.strip())] = version.strip()
    return versions


class OptionalRequirementsTests(unittest.TestCase):
    """LOC-52: o faster-whisper e o que ele puxa ficam num lock à parte, nunca no requirements.txt."""

    def test_optional_lock_is_pinned_and_has_faster_whisper(self):
        lines = _requirement_lines(ROOT / "requirements-opcional.txt")
        for line in lines:
            with self.subTest(line=line):
                self.assertRegex(line.split(";")[0], r"==\S+\s*$")
        self.assertIn("faster-whisper", {_normalize(NAME.match(line).group(1)) for line in lines})

    def test_optional_stays_out_of_the_main_requirements(self):
        self.assertNotIn("faster-whisper", _direct_names())
        self.assertNotIn("faster-whisper", (ROOT / "requirements.txt").read_text(encoding="utf-8"))

    def test_optional_lock_keeps_the_versions_of_the_main_lock(self):
        # O "-c requirements.txt" do requirements-opcional.in: instalar o opcional não troca nada do resto.
        self.assertIn("-c requirements.txt", (ROOT / "requirements-opcional.in").read_text(encoding="utf-8"))
        main = _locked_versions(ROOT / "requirements.txt")
        main_names = {name for name, _ in main}
        for (name, marker), version in _locked_versions(ROOT / "requirements-opcional.txt").items():
            if name not in main_names:
                continue
            with self.subTest(package=name, marker=marker):
                same = [locked for (other, _), locked in main.items() if other == name]
                self.assertIn(version, same)


if __name__ == "__main__":
    unittest.main()

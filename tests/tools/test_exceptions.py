"""The written exceptions for known vulnerabilities."""

from datetime import date, timedelta
from pathlib import Path

import pytest

import check_exceptions

ROOT = Path(__file__).parents[2]
TODAY = date(2026, 12, 23)


def entry(**changes: str | None) -> str:
    fields: dict[str, str | None] = {
        "id": "CVE-2026-0001",
        "scanner": "grype",
        "reason": "No fixed release yet; the function is not used.",
        "owner": "maintainer",
        "expires": "2027-01-31",
    }
    fields.update(changes)
    lines = [f"{name}: {value}" for name, value in fields.items() if value is not None]
    return "  - " + "\n    ".join(lines) + "\n"


def run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], *entries: str, args: tuple[str, ...] = ()
) -> tuple[int, str, str]:
    path = tmp_path / "exceptions.yml"
    path.write_text("exceptions:\n" + "".join(entries) if entries else "exceptions: []\n")
    code = check_exceptions.main([str(path), *args], today=TODAY)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_delivered_file_is_valid(capsys: pytest.CaptureFixture[str]) -> None:
    assert check_exceptions.main([str(ROOT / "security-exceptions.yml")]) == 0


def test_an_empty_list_and_a_complete_entry_are_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(tmp_path, capsys)[0] == 0
    assert run(tmp_path, capsys, entry())[0] == 0


@pytest.mark.parametrize("missing", ["id", "scanner", "reason", "owner", "expires"])
def test_a_missing_field_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    code, _, told = run(tmp_path, capsys, entry(**{missing: None}))
    assert code == 1
    assert missing in told


@pytest.mark.parametrize(
    "changes",
    [
        {"owner": '""'},
        {"reason": '"   "'},
        {"reason": "12"},
        {"expires": '"soon"'},
        {"expires": "2027-01-31 10:00:00"},
        {"scanner": "everything"},
        {"id": '"--help"'},
        {"id": '"CVE-2026-0001 --ignore-vuln CVE-2026-0002"'},
        {"severity": "high"},
        {"id": "ZAP-10038"},
        {"scanner": "zap"},
    ],
    ids=str,
)
def test_a_wrong_or_unknown_field_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], changes: dict[str, str]
) -> None:
    assert run(tmp_path, capsys, entry(**changes))[0] == 1


@pytest.mark.parametrize(
    ("expires", "code"),
    [
        (TODAY - timedelta(days=1), 1),
        (TODAY, 0),
        (TODAY + timedelta(days=180), 0),
        (TODAY + timedelta(days=181), 1),
    ],
)
def test_the_expiry_date_has_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], expires: date, code: int
) -> None:
    assert run(tmp_path, capsys, entry(expires=expires.isoformat()))[0] == code


def test_duplicates_are_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(tmp_path, capsys, entry(), entry(reason="again"))[0] == 1
    assert run(tmp_path, capsys, entry(), entry(scanner="pip-audit"))[0] == 0


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]\n",
        "exceptions:\n",
        "exceptions: {}\n",
        "exceptions: []\nmore: 1\n",
        "exceptions: []\nexceptions: []\n",
        "exceptions:\n  - just text\n",
        "exceptions: [\n",
        "exceptions:\n" + entry() + "    owner: somebody else\n",
    ],
)
def test_a_file_of_another_shape_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    path = tmp_path / "exceptions.yml"
    path.write_text(text)
    assert check_exceptions.main([str(path)], today=TODAY) == 1


def test_a_missing_file_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_exceptions.main([str(tmp_path / "nothing.yml")], today=TODAY) == 1


def test_the_ignore_list_of_each_scanner_holds_its_own_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = (
        entry(),
        entry(id="GHSA-abcd-2345-wxyz", scanner="pip-audit"),
        entry(id="PYSEC-2026-7", scanner="pip-audit"),
    )
    code, listed, _ = run(tmp_path, capsys, *entries, args=("--list", "pip-audit"))
    assert (code, listed.split()) == (0, ["GHSA-abcd-2345-wxyz", "PYSEC-2026-7"])
    code, listed, _ = run(tmp_path, capsys, *entries, args=("--list", "grype"))
    assert (code, listed.split()) == (0, ["CVE-2026-0001"])


def test_one_bad_entry_gives_no_ignore_list_at_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expired = entry(id="CVE-2026-0002", expires="2026-01-01")
    code, listed, _ = run(tmp_path, capsys, entry(), expired, args=("--list", "grype"))
    assert (code, listed) == (1, "")


def test_a_finding_of_the_attack_scan_can_be_excused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    excused = entry(id="ZAP-10038", scanner="zap")
    code, listed, _ = run(tmp_path, capsys, entry(), excused, args=("--list", "zap"))
    assert (code, listed.split()) == (0, ["ZAP-10038"])

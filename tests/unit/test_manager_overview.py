from hive.manager.overview import pick_sections, project_overview

DOC = """# T

Last updated: x

---

## 1. Overall status

| a | b |

## 3. Existing code

old stuff

## 4. New goal: work

| M0 | done |

## 6. Change log

history
"""


def test_pick_sections_keeps_status_and_work_items_only():
    out = pick_sections(DOC)
    assert "Overall status" in out and "M0" in out
    assert "old stuff" not in out and "history" not in out


def test_project_overview_reads_file_and_handles_missing(tmp_path):
    f = tmp_path / "T.md"
    f.write_text(DOC)
    assert project_overview(f)["ok"] is True
    assert project_overview(tmp_path / "none.md")["ok"] is False


def test_real_tracking_file_gives_overview():
    result = project_overview()
    assert result["ok"] and "M14" in result["overview"]

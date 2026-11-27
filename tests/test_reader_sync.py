from pathlib import Path

import pytest

from litrelay.integrations.reader_sync import sync_chapters


def service():
    rows = {}
    calls = []
    queue = {}
    lose = [True]
    book = {"id": 1, "status": "draft", "chapter_ids": []}

    def call(method, path, data=None):
        calls.append((method, path, data))
        if method == "GET" and path.endswith("/chapters"):
            return [{key: row[key] for key in ("id", "title", "book", "status")} for row in rows.values()]
        if method == "POST" and path.endswith("/chapters"):
            cid = len(rows) + 10
            row = {**data, "id": cid, "book": 1}
            rows[cid] = row
            if lose[0]:
                lose[0] = False
                raise OSError("response lost after server create")
            return row
        if method == "GET" and "/audio-status/" in path:
            return {
                "ready": False,
                "timed": False,
                "state": "queued" if path.split("/")[-1] in queue else "none",
                "position": 1 if path.split("/")[-1] in queue else 0,
            }
        if method == "POST" and "/audio-enqueue/" in path:
            queue[path.split("/")[-1]] = True
            return {"queued": True}
        if method == "GET" and "/chapters/" in path:
            return rows[int(path.split("/")[-1])]
        if method == "PATCH" and path == "/books/1":
            book.update(data)
            return {"id": 1, "status": book["status"]}
        if method == "GET" and path == "/books/1":
            return dict(book)
        raise AssertionError((method, path, data))

    return call, rows, calls


def test_sync_reconciles_unknown_create_and_repeated_run_never_duplicates(tmp_path: Path) -> None:
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    (chapters / "0001.txt").write_text("Глава 1. Начало\n\nПолный текст.")
    call, rows, calls = service()
    assert sync_chapters(chapters, book_id=1, call=call, checkpoint=tmp_path / "state.json", audio=True)["total"] == 1
    sync_chapters(chapters, book_id=1, call=call, checkpoint=tmp_path / "state.json", audio=True)
    assert len(rows) == 1
    assert len([x for x in calls if x[0] == "POST" and x[1].endswith("/chapters")]) == 1
    jobs = [x[2] for x in calls if "/audio-enqueue/" in x[1]]
    assert jobs and all("ttl_seconds" not in x and "ttl" not in x for x in jobs)


@pytest.mark.parametrize(
    ("old_title", "old_content"),
    [
        ("Глава 1. Начало", "<p>Старый текст.</p>"),
        ("Глава 1. Начало (голосуйте за главу)", "<p>Новый полный текст.</p>"),
    ],
)
@pytest.mark.parametrize("audio_state", ["ready", "generating"])
def test_changed_spoken_text_requires_explicit_archive(tmp_path: Path, old_title, old_content, audio_state) -> None:
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    (chapters / "0001.txt").write_text("Глава 1. Начало\n\nНовый полный текст.")

    def call(method, path, data=None):
        if path.endswith("/chapters"):
            return [
                {
                    "id": 10,
                    "title": old_title,
                    "content": old_content,
                    "book": 1,
                    "status": "publish",
                }
            ]
        if "audio-status" in path:
            return {"ready": audio_state == "ready", "state": audio_state, "timed": True, "position": 0}
        if method == "GET" and path == "/chapters/10":
            return call("GET", "/books/1/chapters")[0]
        raise AssertionError("Mutation must not happen")

    with pytest.raises(ValueError, match="archive"):
        sync_chapters(chapters, book_id=1, call=call, checkpoint=tmp_path / "state.json")


def test_sync_checks_persisted_book_instead_of_patch_acknowledgement(tmp_path: Path) -> None:
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    (chapters / "0001.txt").write_text("Глава 1. Начало\n\nПолный текст.")
    base, _, _ = service()

    def call(method, path, data=None):
        result = base(method, path, data)
        if method == "GET" and path == "/books/1":
            result["chapter_ids"] = [999]
        return result

    with pytest.raises(RuntimeError, match="order or publication status"):
        sync_chapters(chapters, book_id=1, call=call, checkpoint=tmp_path / "state.json")


def test_foreign_chapter_mapping_blocks_mutation(tmp_path: Path) -> None:
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    (chapters / "0001.txt").write_text("Глава 1. Начало\n\nНовый текст.")
    call, rows, calls = service()
    rows[10] = {"id": 10, "title": "Глава 1. Начало", "content": "Чужая глава", "book": 2, "status": "publish"}
    with pytest.raises(RuntimeError, match="mapping mismatch"):
        sync_chapters(chapters, book_id=1, call=call, checkpoint=tmp_path / "state.json")
    assert not any(method in {"POST", "PATCH"} for method, _, _ in calls)

"""Security tests for study record staging & destination path validation."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.config import Settings
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordInput,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.study import (
    confirm_study_record,
    discard_study_record,
    save_study_record,
)


def _records_dir(settings: Settings) -> Path:
    assert settings.staging_dir is not None
    records = settings.staging_dir / "study_records"
    records.mkdir(parents=True, exist_ok=True)
    return records


def _write_staged(
    records_dir: Path,
    filename: str = "Record - Test.md",
    *,
    study: str = "Ingeniería en Sistemas Computacionales",
    period: str = "C1",
    subject: str = "Algebra",
) -> Path:
    path = records_dir / filename
    path.write_text(
        (
            f"---\ntype: study-record\nstudy: {study}\nperiod: {period}\n"
            f"subject: {subject}\n---\n# Test\n"
        ),
        encoding="utf-8",
    )
    return path


class TestStagingPathTraversal:
    @pytest.mark.asyncio
    async def test_rejects_traversal_and_external_paths_preserving_external_file(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        tmp_path: Path,
    ) -> None:
        client, respx_mock = mock_client
        records = _records_dir(sample_settings)
        external_file = tmp_path / "fuera.md"
        external_file.write_text("SECRET DATA", encoding="utf-8")

        put_route = respx_mock.put(url__regex=r".*").mock(return_value=httpx.Response(204))

        traversal_candidates = [
            "../../fuera.md",
            str(records / ".." / ".." / ".." / "fuera.md"),
            str(external_file),
            str(sample_settings.vault_root / "Home.md"),
            str(sample_settings.staging_dir / "other.md"),
            "",
            "   ",
            "bad\x00path.md",
        ]

        for bad_path in traversal_candidates:
            with pytest.raises(ValueError):
                await confirm_study_record(
                    ConfirmStudyRecordInput(staging_path=bad_path),
                    sample_settings,
                    client,
                )
            with pytest.raises(ValueError):
                await discard_study_record(
                    DiscardStudyRecordInput(staging_path=bad_path),
                    sample_settings,
                )

        assert external_file.exists()
        assert external_file.read_text(encoding="utf-8") == "SECRET DATA"
        assert not put_route.called


class TestStagingSymlinksAndSpecialFiles:
    @pytest.mark.asyncio
    async def test_rejects_symlink_file_pointing_outside_staging(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        tmp_path: Path,
    ) -> None:
        client, _ = mock_client
        records = _records_dir(sample_settings)
        external = tmp_path / "external_secret.md"
        external.write_text("do not delete or read", encoding="utf-8")

        symlink_in_staging = records / "evil_link.md"
        symlink_in_staging.symlink_to(external)

        with pytest.raises(ValueError, match="symlink"):
            await confirm_study_record(
                ConfirmStudyRecordInput(staging_path=str(symlink_in_staging)),
                sample_settings,
                client,
            )
        with pytest.raises(ValueError, match="symlink"):
            await discard_study_record(
                DiscardStudyRecordInput(staging_path=str(symlink_in_staging)),
                sample_settings,
            )

        assert external.exists()
        assert external.read_text(encoding="utf-8") == "do not delete or read"
        assert symlink_in_staging.is_symlink()

    @pytest.mark.asyncio
    async def test_rejects_symlink_subdirectory_inside_staging(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        tmp_path: Path,
    ) -> None:
        client, _ = mock_client
        records = _records_dir(sample_settings)
        external_dir = tmp_path / "outside_dir"
        external_dir.mkdir()
        target = external_dir / "note.md"
        target.write_text("outside", encoding="utf-8")

        sub_link = records / "linked_dir"
        sub_link.symlink_to(external_dir)
        nested = sub_link / "note.md"

        with pytest.raises(ValueError, match=r"(?i)symlink"):
            await confirm_study_record(
                ConfirmStudyRecordInput(staging_path=str(nested)),
                sample_settings,
                client,
            )
        with pytest.raises(ValueError, match=r"(?i)symlink"):
            await discard_study_record(
                DiscardStudyRecordInput(staging_path=str(nested)),
                sample_settings,
            )
        assert target.exists()

    @pytest.mark.asyncio
    async def test_rejects_staging_root_directories_missing_and_non_regular_files(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
    ) -> None:
        client, _ = mock_client
        records = _records_dir(sample_settings)
        subdir = records / "nested_dir"
        subdir.mkdir()
        fifo_path = records / "named_pipe.md"
        os.mkfifo(fifo_path)
        missing = records / "does_not_exist.md"

        for bad in (records, subdir, fifo_path, missing):
            with pytest.raises(ValueError):
                await confirm_study_record(
                    ConfirmStudyRecordInput(staging_path=str(bad)),
                    sample_settings,
                    client,
                )
            with pytest.raises(ValueError):
                await discard_study_record(
                    DiscardStudyRecordInput(staging_path=str(bad)),
                    sample_settings,
                )


class TestDestinationSegmentValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "malicious",
        [
            "",
            "   ",
            "../00 System",
            "../../secret",
            "a/b",
            "a\\b",
            "..",
            ".",
            ".obsidian",
            "CON",
            "nul.md",
            "sub\x00ject",
            "sub\nject",
        ],
    )
    async def test_rejects_malicious_subject_in_save_study_record(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        malicious: str,
    ) -> None:
        client, respx_mock = mock_client
        quoted_config = quote("00 System/VitaOS Config.md", safe="/")
        respx_mock.get(f"/vault/{quoted_config}").mock(
            return_value=httpx.Response(200, text="---\ncurrent_period: C1\n---\n")
        )

        inp = StudyRecordInput(
            subject=malicious,
            hours=1.0,
            difficulty=5,
            performance=80,
        )
        with pytest.raises(ValueError):
            await save_study_record(inp, sample_settings, client)

    @pytest.mark.asyncio
    async def test_rejects_malicious_frontmatter_segments_in_confirm_study_record(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
    ) -> None:
        client, respx_mock = mock_client
        records = _records_dir(sample_settings)
        put_route = respx_mock.put(url__regex=r".*").mock(return_value=httpx.Response(204))

        for kwargs in (
            {"study": "../00 System"},
            {"period": "C1/../../00 System"},
            {"subject": "..\\evil"},
            {"subject": "CON"},
            {"period": ""},
        ):
            staged = _write_staged(records, "Record - Malicious.md", **kwargs)
            with pytest.raises(ValueError):
                await confirm_study_record(
                    ConfirmStudyRecordInput(staging_path=str(staged)),
                    sample_settings,
                    client,
                )

        assert not put_route.called

    @pytest.mark.asyncio
    async def test_rejects_symlink_inside_vault_destination(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        tmp_path: Path,
    ) -> None:
        client, respx_mock = mock_client
        records = _records_dir(sample_settings)
        today = date.today().isoformat()
        staged = _write_staged(
            records,
            f"Record - Estudio Algebra {today}.md",
            subject="Algebra",
        )
        outside = tmp_path / "outside_vault"
        outside.mkdir()
        estudios_dir = sample_settings.vault_root / "04 Estudios"
        estudios_dir.mkdir(parents=True)
        (estudios_dir / "Ingeniería en Sistemas Computacionales").symlink_to(outside)

        put_route = respx_mock.put(url__regex=r".*").mock(return_value=httpx.Response(204))

        with pytest.raises(ValueError, match=r"(?i)symlink"):
            await confirm_study_record(
                ConfirmStudyRecordInput(staging_path=str(staged)),
                sample_settings,
                client,
            )
        assert not put_route.called



class TestStudyRecordFrontmatterValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "frontmatter",
        [
            "type: note\nstudy: Systems\nperiod: C1\nsubject: Algebra",
            "study: Systems\nperiod: C1\nsubject: Algebra",
            "type: study-record\nperiod: C1\nsubject: Algebra",
            "type: study-record\nstudy: Systems\nsubject: Algebra",
            "type: study-record\nstudy: Systems\nperiod: C1",
        ],
    )
    async def test_confirm_rejects_wrong_type_or_missing_required_fields(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
        frontmatter: str,
    ) -> None:
        client, respx_mock = mock_client
        records = _records_dir(sample_settings)
        staged = records / "invalid-record.md"
        staged.write_text(
            f"---\n{frontmatter}\n---\n# Not a valid study record\n",
            encoding="utf-8",
        )
        put_route = respx_mock.put(url__regex=r".*").mock(return_value=httpx.Response(204))

        with pytest.raises(ValueError, match="Invalid study record"):
            await confirm_study_record(
                ConfirmStudyRecordInput(staging_path=str(staged)),
                sample_settings,
                client,
            )

        assert staged.exists()
        assert not put_route.called

    @pytest.mark.asyncio
    async def test_confirm_rejects_non_markdown_staging_file(
        self,
        mock_client: tuple[ObsidianClient, respx.MockRouter],
        sample_settings: Settings,
    ) -> None:
        client, respx_mock = mock_client
        records = _records_dir(sample_settings)
        staged = records / "record.txt"
        staged.write_text(
            "---\ntype: study-record\nstudy: Systems\nperiod: C1\nsubject: Algebra\n---\n",
            encoding="utf-8",
        )
        put_route = respx_mock.put(url__regex=r".*").mock(return_value=httpx.Response(204))

        with pytest.raises(ValueError, match="only Markdown"):
            await confirm_study_record(
                ConfirmStudyRecordInput(staging_path=str(staged)),
                sample_settings,
                client,
            )

        assert staged.exists()
        assert not put_route.called


from __future__ import annotations

import base64
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree


SCRIPT = Path(__file__).resolve().parents[1] / "files" / "verify_iol_export.py"
SPEC = importlib.util.spec_from_file_location("verify_iol_export", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
LAB_ID = "11111111-1111-4111-8111-111111111111"


class VerifyIolExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.lab = self.root / "lab.unl"
        self.state = self.root / "tmp"
        self.state.mkdir()

    def write_lab(self, iol_count: int, vpcs_count: int, configs: set[int]) -> None:
        root = ElementTree.Element("lab", {"id": LAB_ID})
        nodes = ElementTree.SubElement(ElementTree.SubElement(root, "topology"), "nodes")
        for node_id in range(1, iol_count + 1):
            ElementTree.SubElement(
                nodes, "node", {"id": str(node_id), "name": f"IOL-{node_id}", "type": "iol"}
            )
        for node_id in range(iol_count + 1, iol_count + vpcs_count + 1):
            ElementTree.SubElement(
                nodes, "node", {"id": str(node_id), "name": f"PC-{node_id}", "type": "vpcs"}
            )
        saved = ElementTree.SubElement(ElementTree.SubElement(root, "objects"), "configs")
        for node_id in sorted(configs):
            config = ElementTree.SubElement(saved, "config", {"id": str(node_id)})
            config.text = base64.b64encode(f"hostname IOL-{node_id}\n".encode()).decode()
        ElementTree.ElementTree(root).write(self.lab, encoding="utf-8")

    def write_nvram(self, *node_ids: int) -> None:
        for node_id in node_ids:
            node_dir = self.state / "0" / LAB_ID / str(node_id)
            node_dir.mkdir(parents=True)
            (node_dir / f"nvram_{node_id << 4:05d}").write_bytes(b"saved device state")

    def write_embedded_config(self, node_id: int, content: bytes) -> None:
        tree = ElementTree.parse(self.lab)
        configs = tree.find("./objects/configs")
        config = next(
            (item for item in configs.findall("config") if item.get("id") == str(node_id)),
            None,
        )
        if config is None:
            config = ElementTree.SubElement(configs, "config", {"id": str(node_id)})
        config.text = base64.b64encode(content).decode()
        tree.write(self.lab)

    def test_missing_configured_iol_nodes_fail_as_a_group(self) -> None:
        self.write_lab(7, 4, {8, 9, 10, 11})
        self.write_nvram(1, 2, 3, 7)
        with self.assertRaisesRegex(ValueError, "IOL-1 \\(id 1\\).*, IOL-7 \\(id 7\\)"):
            MODULE.verify(self.lab, self.state)

    def test_configured_iol_nodes_pass_with_unconfigured_peers(self) -> None:
        self.write_lab(7, 4, {1, 2, 3, 7, 8, 9, 10, 11})
        self.write_nvram(1, 2, 3, 7)
        self.assertEqual(MODULE.verify(self.lab, self.state), (4, 7))

    def test_multiple_iol_and_vpcs_configs_pass(self) -> None:
        self.write_lab(11, 5, set(range(1, 17)))
        self.write_nvram(*range(1, 12))
        self.assertEqual(MODULE.verify(self.lab, self.state), (11, 11))

    def test_unconfigured_iol_nodes_without_nvram_pass(self) -> None:
        self.write_lab(3, 2, set())
        self.assertEqual(MODULE.verify(self.lab, self.state), (0, 3))

    def test_lab_without_iol_does_not_require_a_lab_id(self) -> None:
        self.lab.write_text('<lab name="routing"/>')
        self.assertEqual(MODULE.verify(self.lab, self.state), (0, 0))

    def test_saved_vpcs_configuration_must_match_the_export(self) -> None:
        startup = self.state / "0" / LAB_ID / "1" / "startup.vpc"
        startup.parent.mkdir(parents=True)
        startup.write_bytes(b"ip 192.0.2.10/24\n")
        for embedded in (None, b"ip 192.0.2.20/24\n", startup.read_bytes()):
            with self.subTest(embedded=embedded):
                self.write_lab(0, 2, set())
                if embedded is not None:
                    self.write_embedded_config(1, embedded)
                if embedded == startup.read_bytes():
                    MODULE.verify_vpcs(self.lab, self.state)
                else:
                    with self.assertRaisesRegex(ValueError, "PC-1 .*missing or stale"):
                        MODULE.verify_vpcs(self.lab, self.state)

    def test_multiple_vpcs_startup_files_are_ambiguous(self) -> None:
        self.write_lab(0, 1, {1})
        for tenant in ("0", "1"):
            startup = self.state / tenant / LAB_ID / "1" / "startup.vpc"
            startup.parent.mkdir(parents=True)
            startup.write_bytes(b"ip 192.0.2.10/24\n")
        with self.assertRaisesRegex(ValueError, "configuration path is invalid or ambiguous"):
            MODULE.verify_vpcs(self.lab, self.state)

    def test_missing_vpcs_configuration_does_not_emit_success_receipt(self) -> None:
        self.write_lab(0, 1, set())
        startup = self.state / "0" / LAB_ID / "1" / "startup.vpc"
        startup.parent.mkdir(parents=True)
        startup.write_bytes(b"ip 192.0.2.10/24\n")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--lab", str(self.lab), "--node-state-root", str(self.state)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("saved VPCS startup configuration", result.stderr)
        self.assertNotIn(MODULE.RECEIPT_PREFIX, result.stdout)

    def test_empty_nvram_is_not_accepted(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        next(self.state.glob("**/nvram_*")).write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "empty NVRAM"):
            MODULE.verify(self.lab, self.state)

    def test_invalid_embedded_config_is_not_accepted(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        tree = ElementTree.parse(self.lab)
        tree.find("./objects/configs/config").text = "not-base64"
        tree.write(self.lab)
        with self.assertRaisesRegex(ValueError, "IOL-1 \\(id 1\\)"):
            MODULE.verify(self.lab, self.state)

    def test_verification_without_recovery_context_rejects_missing_nvram(self) -> None:
        self.write_lab(1, 0, set())
        (self.state / "0" / LAB_ID / "1").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "NVRAM missing"):
            MODULE.verify(self.lab, self.state)

    def test_recovery_rejects_unsupported_nvram_entries(self) -> None:
        for entry_type in ("directory", "symlink"):
            with self.subTest(entry_type=entry_type):
                self.write_lab(1, 0, set())
                node_dir = self.state / "0" / LAB_ID / "1"
                node_dir.mkdir(parents=True, exist_ok=True)
                nvram = node_dir / "nvram_00016"
                if entry_type == "directory":
                    nvram.mkdir()
                else:
                    target = self.root / "saved-nvram"
                    target.write_bytes(b"saved device state")
                    nvram.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "unsupported NVRAM entry"):
                    MODULE.verify(self.lab, self.state)
                with patch.object(MODULE, "build_opener"), self.assertRaisesRegex(
                    ValueError, "saved NVRAM path is unsupported"
                ):
                    MODULE.recover(
                        self.lab,
                        self.state,
                        api_base_url="http://127.0.0.1",
                        api_lab="lab.unl",
                        cookie="PHPSESSID=test",
                        iou_export=Path("/opt/unetlab/scripts/iou_export"),
                        timeout=30,
                        validate_certs=True,
                    )
                if entry_type == "directory":
                    nvram.rmdir()
                else:
                    nvram.unlink()

    def test_never_started_node_without_nvram_has_no_saved_state(self) -> None:
        self.write_lab(1, 0, set())
        (self.state / "0" / LAB_ID / "1").mkdir(parents=True)
        with patch.object(MODULE, "build_opener") as opener, patch.object(
            MODULE.subprocess, "run"
        ) as run:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual((recovered, unconfigured), (0, {"1"}))
        self.assertEqual(MODULE.verify(self.lab, self.state, unconfigured), (0, 1))
        run.assert_not_called()
        opener.return_value.open.assert_not_called()

    def test_embedded_config_is_retained_when_nvram_is_absent(self) -> None:
        self.write_lab(1, 0, {1})
        (self.state / "0" / LAB_ID / "1").mkdir(parents=True)
        with patch.object(MODULE, "build_opener") as opener, patch.object(
            MODULE.subprocess, "run"
        ) as run:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual((recovered, unconfigured), (0, set()))
        self.assertEqual(MODULE.verify(self.lab, self.state), (1, 1))
        run.assert_not_called()
        opener.return_value.open.assert_not_called()

    def test_stopped_iol_config_is_sent_through_eve_api(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        opener = MagicMock()
        def api_open(request, timeout):
            self.write_embedded_config(1, b"hostname IOL-1\n")
            return io.BytesIO(b'{"code":201,"status":"success"}')

        opener.open.side_effect = api_open
        export = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"hostname IOL-1\n", stderr=b""
        )
        with patch.object(MODULE, "build_opener", return_value=opener), patch.object(
            MODULE.subprocess, "run", return_value=export
        ) as run:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="student/routing lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )

        self.assertEqual(recovered, 1)
        self.assertEqual(unconfigured, set())
        self.assertEqual(run.call_args.args[0][-1], "/dev/stdout")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "PUT")
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1/api/labs/student/routing%20lab.unl/configs/1",
        )
        self.assertEqual(json.loads(request.data), {"data": "hostname IOL-1\n"})

    def test_recovery_does_not_replace_existing_config(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"hostname IOL-1\n", stderr=b""
        )
        with patch.object(MODULE.subprocess, "run", return_value=export) as run, patch.object(
            MODULE, "build_opener"
        ) as opener:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual(recovered, 0)
        self.assertEqual(unconfigured, set())
        run.assert_called_once()
        opener.return_value.open.assert_not_called()

    def test_stale_embedded_config_is_refreshed(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"hostname IOL-NEW\n", stderr=b""
        )
        opener = MagicMock()

        def api_open(request, timeout):
            self.write_embedded_config(1, b"hostname IOL-NEW\n")
            return io.BytesIO(b'{"code":201,"status":"success"}')

        opener.open.side_effect = api_open
        with patch.object(MODULE.subprocess, "run", return_value=export), patch.object(
            MODULE, "build_opener", return_value=opener
        ):
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual((recovered, unconfigured), (1, set()))
        self.assertEqual(
            MODULE._config_bytes(MODULE._lab_state(self.lab)[2]["1"]),
            b"hostname IOL-NEW\n",
        )

    def test_success_response_without_persisted_config_fails(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"hostname IOL-1\n", stderr=b""
        )
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(
            b'{"code":201,"status":"success"}'
        )
        with patch.object(MODULE.subprocess, "run", return_value=export), patch.object(
            MODULE, "build_opener", return_value=opener
        ):
            with self.assertRaisesRegex(ValueError, "was not persisted"):
                MODULE.recover(
                    self.lab,
                    self.state,
                    api_base_url="http://127.0.0.1",
                    api_lab="lab.unl",
                    cookie="PHPSESSID=test",
                    iou_export=Path("/opt/unetlab/scripts/iou_export"),
                    timeout=30,
                    validate_certs=True,
                )

    def test_started_unconfigured_iol_does_not_block_preservation(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[],
            returncode=3,
            stdout=b"",
            stderr=b"nvram_export: no startup config\n",
        )
        with patch.object(MODULE.subprocess, "run", return_value=export), patch.object(
            MODULE, "build_opener"
        ) as opener:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual((recovered, unconfigured), (0, {"1"}))
        self.assertEqual(MODULE.verify(self.lab, self.state, unconfigured), (0, 1))
        opener.return_value.open.assert_not_called()

    def test_restored_embedded_config_survives_without_new_startup_config(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[],
            returncode=3,
            stdout=b"",
            stderr=b"nvram_export: no startup config\n",
        )
        with patch.object(MODULE.subprocess, "run", return_value=export), patch.object(
            MODULE, "build_opener"
        ) as opener:
            recovered, unconfigured = MODULE.recover(
                self.lab,
                self.state,
                api_base_url="http://127.0.0.1",
                api_lab="lab.unl",
                cookie="PHPSESSID=test",
                iou_export=Path("/opt/unetlab/scripts/iou_export"),
                timeout=30,
                validate_certs=True,
            )
        self.assertEqual((recovered, unconfigured), (0, set()))
        self.assertEqual(MODULE.verify(self.lab, self.state, unconfigured), (1, 1))
        opener.return_value.open.assert_not_called()

    def test_recovery_fails_when_saved_nvram_cannot_be_exported(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        export = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"", stderr=b"invalid NVRAM"
        )
        with patch.object(MODULE.subprocess, "run", return_value=export), patch.object(
            MODULE, "build_opener"
        ) as opener:
            with self.assertRaisesRegex(ValueError, "saved NVRAM could not be exported"):
                MODULE.recover(
                    self.lab,
                    self.state,
                    api_base_url="http://127.0.0.1",
                    api_lab="lab.unl",
                    cookie="PHPSESSID=test",
                    iou_export=Path("/opt/unetlab/scripts/iou_export"),
                    timeout=30,
                    validate_certs=True,
                )
        opener.return_value.open.assert_not_called()

    def test_recovery_fails_when_eve_rejects_config(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(
            b'{"status":"fail","message":"update failed"}'
        )
        export = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"hostname IOL-1\n", stderr=b""
        )
        with patch.object(MODULE, "build_opener", return_value=opener), patch.object(
            MODULE.subprocess, "run", return_value=export
        ):
            with self.assertRaisesRegex(ValueError, "EVE-NG config API rejected"):
                MODULE.recover(
                    self.lab,
                    self.state,
                    api_base_url="http://127.0.0.1",
                    api_lab="lab.unl",
                    cookie="PHPSESSID=test",
                    iou_export=Path("/opt/unetlab/scripts/iou_export"),
                    timeout=30,
                    validate_certs=True,
                )

    def test_main_emits_versioned_receipt_after_success(self) -> None:
        self.write_lab(1, 0, {1})
        self.write_nvram(1)
        stdout = io.StringIO()
        with patch.object(
            sys,
            "argv",
            [
                str(SCRIPT),
                "--lab",
                str(self.lab),
                "--node-state-root",
                str(self.state),
            ],
        ), patch("sys.stdout", stdout):
            self.assertEqual(MODULE.main(), 0)

        self.assertEqual(
            stdout.getvalue().strip(),
            "HYOPS_EVE_IOL_VERIFY_RECEIPT v=1 status=ok "
            "expected=1 total=1 recovered=0 unconfigured=0",
        )

    def test_main_reports_node_without_saved_state(self) -> None:
        self.write_lab(1, 0, set())
        (self.state / "0" / LAB_ID / "1").mkdir(parents=True)
        stdout = io.StringIO()
        with patch.object(
            sys,
            "argv",
            [
                str(SCRIPT),
                "--lab",
                str(self.lab),
                "--node-state-root",
                str(self.state),
                "--recover",
                "--api-base-url",
                "http://127.0.0.1",
                "--api-lab",
                "lab.unl",
            ],
        ), patch.dict(
            MODULE.os.environ, {"HYOPS_EVE_API_COOKIE": "PHPSESSID=test"}
        ), patch.object(MODULE, "build_opener"), patch("sys.stdout", stdout):
            self.assertEqual(MODULE.main(), 0)

        self.assertEqual(
            stdout.getvalue().strip(),
            "HYOPS_EVE_IOL_VERIFY_RECEIPT v=1 status=ok "
            "expected=0 total=1 recovered=0 unconfigured=1",
        )

    def test_main_does_not_emit_receipt_after_failure(self) -> None:
        self.write_lab(1, 0, set())
        self.write_nvram(1)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(
            sys,
            "argv",
            [
                str(SCRIPT),
                "--lab",
                str(self.lab),
                "--node-state-root",
                str(self.state),
            ],
        ), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            self.assertEqual(MODULE.main(), 1)

        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn(MODULE.RECEIPT_PREFIX, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

import queue
import unittest
from unittest.mock import patch

import drivers
import printer_auto as app
import usbio


class PrinterTests(unittest.TestCase):
    def setUp(self):
        self.window = app.App.__new__(app.App)
        self.window.new = queue.Queue()
        self.window.scan_failed = False
        self.window.seen = {"P": {"path": "P"}}

    @patch.object(usbio, "list_printers", side_effect=OSError)
    def test_scan_error_preserves_devices(self, scan):
        with self.assertRaises(OSError):
            self.window.scan()
        self.assertIn("P", self.window.seen)
        self.assertTrue(self.window.new.empty())

    @patch.object(usbio, "interface_paths", return_value=["P"])
    @patch.object(usbio, "get_1284", side_effect=OSError)
    def test_busy_port(self, read, paths):
        self.assertFalse(self.window.scan())
        self.assertTrue(self.window.new.empty())

    @patch.object(usbio, "list_printers", return_value=[])
    def test_disconnect_once(self, scan):
        self.assertTrue(self.window.scan())
        self.assertEqual(self.window.new.get_nowait(), ("gone", "P"))
        self.assertFalse(self.window.scan())

    @patch.object(drivers.time, "sleep")
    @patch.object(drivers, "queues_on", return_value=[("Q", "Microsoft IPP Class Driver")])
    def test_generic_driver(self, queues, sleep):
        with self.assertRaises(RuntimeError):
            drivers.verify_driver("USB001")

    @patch.object(drivers.time, "sleep")
    @patch.object(drivers, "queues_on", side_effect=[[], [("Q", "EPSON L3250")]])
    def test_delayed_driver(self, queues, sleep):
        drivers.verify_driver("USB001")
        sleep.assert_called_once()

    def test_cleanup_stops_on_failed_inventory(self):
        # Shadow all system commands in a separate PowerShell process.
        mocks = """
function Get-PnpDevice { param([switch]$PresentOnly) Write-Error 'inventory failed' }
function Get-Printer { throw 'unexpected printer query' }
function Remove-Printer { throw 'unexpected removal' }
function pnputil { throw 'unexpected removal' }
"""
        with self.assertRaisesRegex(RuntimeError, "inventory failed"):
            drivers.ps(mocks + drivers.CLEANUP_SCRIPT % "EPSON")

    def test_refresh_waits_for_ewr(self):
        import threading
        import ewr
        window = self.window
        window.refresh_requested = threading.Event()
        window.refresh_requested.set()
        with patch.object(ewr, "busy", side_effect=[True, False]
        ), patch.object(app.time, "sleep"), patch.object(
            window.refresh_requested, "wait", side_effect=SystemExit
        ), patch.object(window, "scan", return_value=False) as scan:
            with self.assertRaises(SystemExit):
                window.watch()
            scan.assert_called_once_with(True)


class LaserTests(unittest.TestCase):
    def printer(self, model="SCX-3400 Series", commands="SPL,FWV", brand="Samsung"):
        return app.vendors.make(dict(MFG=brand, MDL=model, CMD=commands, path="USB-test"))

    @patch.object(usbio, "write_raw")
    @patch.object(drivers, "queues_on", side_effect=AssertionError)
    def test_direct_samsung(self, queues, send):
        for model in ("SCX-3400 Series", "ML-2160 Series"):
            self.printer(model).test_page()
            path, data = send.call_args.args
            self.assertEqual(path, "USB-test")
            self.assertIn(b"ENTER LANGUAGE = QPDL", data[:300])
            self.assertNotIn(b"@PJL DEFAULT", data)
            self.assertTrue(data.endswith(b"\x01\x00\x01\x09\x1b%-12345X"))

    def test_languages(self):
        import laser_page
        for cmd in ("PCLXL", "PCL6", "PCLmS", "SPL", "GDI"):
            self.assertIsNone(self.printer("LaserJet 1018", cmd, "HP").protocol)
        for cmd,lang in (("PCL 5e","PCL5"), ("POSTScript 3","PostScript")):
            self.assertEqual(self.printer("LaserJet 400",cmd,"HP").protocol,lang)
            self.assertGreater(len(laser_page.payload(lang)),500000)

    def test_inkjet(self):
        self.assertIsInstance(self.printer("L3250 Series","ESCPL2","Epson"),app.vendors.Epson)
        self.assertIsInstance(self.printer("G3010","BJL","Canon"),app.vendors.Canon)
        self.assertIsInstance(self.printer("Smart Tank 520","PCL3","HP"),app.vendors.HP)

    @patch.object(usbio, "write_raw")
    @patch.object(drivers, "port_of",return_value="USB001")
    @patch.object(drivers, "queues_on",return_value=[])
    def test_no_driver(self, queues, port, send):
        p = self.printer("MF3010","CAPT","Canon")
        p.port = "USB001"
        with self.assertRaises(RuntimeError):
            p.test_page()
        send.assert_not_called()

    @patch("laser_page.render")
    @patch.object(drivers, "port_of",return_value="USB001")
    @patch.object(drivers, "queues_on",return_value=[("P2200", "Pantum P2200")])
    def test_existing_queue(self, queues, port, render):
        p = self.printer("P2200","GDI","Pantum")
        p.port = "USB001"
        p.test_page()
        self.assertEqual(render.call_args.args[0], "P2200")
        self.assertEqual(render.call_args.args[1].mode, "RGB")


class InkjetTests(unittest.TestCase):
    def setUp(self):
        self.printer = app.vendors.make(dict(MFG="Epson", MDL="L3250", path="device"))
        self.printer.port = "USB003"

    @patch("laser_page.render")
    @patch.object(drivers, "queues_on", return_value=[("Generic","Microsoft IPP Class Driver"),("Epson","EPSON L3250")])
    @patch.object(drivers, "port_of", return_value="USB003")
    def test_color(self, port, queues, render):
        import inkjet_page
        self.assertEqual(inkjet_page.print_page(self.printer), "Epson")
        name, page = render.call_args.args
        self.assertEqual(name, "Epson")
        self.assertEqual(page.size, (2480,3508))
        self.assertEqual([page.getpixel((2200,1700+i*115)) for i in range(4)],
                         [(0,255,255),(255,0,255),(255,255,0),(0,0,0)])

    def test_sample_header(self):
        from datetime import date
        from PIL import ImageChops
        import inkjet_page
        first = inkjet_page.chart("Epson L3250", date(2026, 1, 1))
        second = inkjet_page.chart("Canon G3010", date(2026, 1, 2))
        diff = ImageChops.difference(first, second)
        self.assertTrue(diff.crop((320, 450, 1580, 550)).getbbox())
        self.assertTrue(diff.crop((1750, 450, 2327, 550)).getbbox())
        self.assertIsNone(diff.crop((0, 550, 2480, 3508)).getbbox())

    @patch("laser_page.render")
    @patch.object(drivers, "queues_on", return_value=[("A","Epson"),("B","Canon")])
    @patch.object(drivers, "port_of", return_value="USB003")
    def test_ambiguous(self, port, queues, render):
        import inkjet_page
        with self.assertRaises(RuntimeError):
            inkjet_page.print_page(self.printer)
        render.assert_not_called()

    @patch.object(drivers, "port_of", return_value="USB004")
    @patch.object(drivers, "queues_on")
    def test_moved(self, queues, port):
        import inkjet_page
        with self.assertRaises(RuntimeError):
            inkjet_page.print_page(self.printer)
        queues.assert_not_called()


class EwrTests(unittest.TestCase):
    path = r"usb#vid_04b8&pid_1234#A"
    other = r"usb#vid_04b8&pid_1234#B"

    @patch("ewr._run")
    @patch.object(usbio, "interface_paths", return_value=[other])
    def test_disconnected_target(self, paths, run):
        with self.assertRaises(app.ewr.EwrError):
            app.ewr.clean(self.path, 0)
        run.assert_not_called()

    @patch("ewr._run", return_value=({"ok": True, "data": {"interfaces": []}}, []))
    @patch.object(usbio, "interface_paths", return_value=[path, other])
    def test_no_ambiguous_write(self, paths, run):
        with self.assertRaises(app.ewr.EwrError):
            app.ewr.clean(self.path, 3)
        run.assert_called_once_with(["--list"], 20.0)

    @patch("ewr._run")
    @patch.object(usbio, "interface_paths", return_value=[path, other])
    def test_match_interface(self, paths, run):
        run.return_value = ({"ok": True, "data": {"interfaces": [
            {"index": 1, "path": self.other}, {"index": 2, "path": self.path}]}}, [])
        self.assertEqual(app.ewr._iface_args(self.path), ["--interface", "2"])

    @patch("ewr.clean", side_effect=app.ewr.NotSupported("нет модели"))
    def test_unsupported(self, clean):
        from unittest.mock import Mock
        session = Mock()
        session.p = app.vendors.make(dict(MFG="EPSON", MDL="L3250", path=self.path))
        with self.assertRaises(app.ewr.NotSupported):
            app.Session.do_clean(session, 1)
        clean.assert_called_once_with(self.path, 1, log=session.detail)

    @patch("ewr.reset_pampers", return_value=([], [], {"writes":{"total": 3, "verified": 2}}))
    def test_incomplete_reset(self, reset):
        from unittest.mock import Mock
        session = Mock()
        with self.assertRaises(RuntimeError):
            app.Session.do_reset(session)
        session.say.assert_not_called()

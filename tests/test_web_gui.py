"""Desktop launcher integration tests. Use a real loopback socket and isolated XDG data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, redirect_stdout
from http.client import HTTPConnection
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode
import zipfile

from spice2tux import __main__ as cli
from spice2tux import amdgpu, audio, audio_health, commands, config, diagnostics, directx, display, game, pcsc, privacy, runtime_setup, shortcuts, web_gui

def setUpModule():
    # Don't depend on what's plugged into this computer, or keep its screen on.
    for patch in (mock.patch.object(cli.lights, "SYS_HIDRAW", Path("/nonexistent")),
                  mock.patch.object(cli.inhibit, "inhibit_idle", lambda *_, **__: nullcontext())):
        patch.start()
        unittest.addModuleCleanup(patch.stop)


NODE = shutil.which("node")
# Minimal PE headers with the signature at offset 64 and a COFF machine field.
PE_HEADER = b"MZ" + bytes(58) + b"\x40\0\0\0PE\0\0"
PE64 = PE_HEADER + b"\x64\x86"
PE86 = PE_HEADER + b"\x4c\x01"


class IsolatedLibrary(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.game = self.root / "Games" / "Game #1 & friends"
        self.game.mkdir(parents=True)
        self.path = str(self.game)
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"),
        }, clear=True))
        self.state = config.game_state_dir(self.game)
        self.prefix = self.state / "prefix"
        self.xml = game.spicecfg_path(self.game, self.prefix, None)


class GameDataTests(IsolatedLibrary):
    def test_date_code_updates_when_the_game_does(self):
        config.register_game(self.game, "Cabinet")
        (self.game / "prop").mkdir()
        bootstrap = self.game / "prop/bootstrap.xml"
        bootstrap.write_text("<config><release_code>2015000000</release_code></config>")
        before = web_gui._fingerprint(self.game)
        self.assertEqual(web_gui._game_data(config.GameEntry(self.path, "Cabinet"))["date_code"], "2015000000")
        bootstrap.write_text("<config><release_code>2016000000</release_code> </config>")
        self.assertNotEqual(web_gui._fingerprint(self.game), before)
        self.assertEqual(web_gui._game_data(config.GameEntry(self.path, "Cabinet"))["date_code"], "2016000000")
        config.save_game_config(self.state, config.GameConfig(extra_spice_args=["-e", "other.xml"]))
        for path in (self.game / "prop/ea3-config.xml", self.game / "other.xml"):
            path.write_text("<ea3/>")
            before = web_gui._fingerprint(self.game)
            path.write_text("<ea3> </ea3>")
            self.assertNotEqual(web_gui._fingerprint(self.game), before, path.name)

    def test_generic_title_needs_a_nonempty_file_and_wine_registry(self):
        entry = config.GameEntry(self.path, "Cabinet")
        initial = web_gui._game_data(entry)
        self.assertFalse(initial["has_game_data"])
        for key in ("detected_title", "detected_arch", "detected_spice_exe"):
            self.assertEqual(initial[key], "")
        self.assertEqual(initial["date_code"], "")
        self.assertIs(initial["has_prefix"], False)
        self.assertIs(initial["has_spicecfg"], False)
        self.assertFalse(self.state.exists())
        self.xml.parent.mkdir(parents=True)
        self.xml.touch()
        (self.prefix / "user.reg").touch()
        empty = web_gui._game_data(entry)
        self.assertIs(empty["has_prefix"], True)
        self.assertIs(empty["has_spicecfg"], False)
        self.xml.write_text("<games/>")
        self.assertIs(web_gui._game_data(entry)["has_spicecfg"], True)
        self.assertEqual(list(self.game.iterdir()), [])

    def test_known_title_requires_its_own_spicecfg_entry(self):
        entry = config.GameEntry(self.path, "Cabinet", "KFC")
        self.xml.parent.mkdir(parents=True)
        for contents in ("", "<games>", '<games><game name="Beatmania IIDX"/></games>'):
            self.xml.write_text(contents)
            self.assertFalse(web_gui._game_data(entry)["has_spicecfg"])
        self.xml.write_text('<games><game name="Sound Voltex"><buttons/></game></games>')
        self.assertTrue(web_gui._game_data(entry)["has_spicecfg"])

    def test_prefix_and_cfgpath_overrides_stay_outside_game(self):
        entry = config.GameEntry(self.path, "Cabinet")
        prefix = self.root / "shared"
        (prefix / "dosdevices").mkdir(parents=True)
        (prefix / "drive_c").mkdir()
        (prefix / "dosdevices/c:").symlink_to(prefix / "drive_c")
        (prefix / "user.reg").touch()
        custom = prefix / "drive_c/custom.xml"
        custom.write_text("<games/>")
        config.save_game_config(self.state, config.GameConfig(extra_spice_args=["-cfgpath", r"C:\custom.xml"]))
        with mock.patch.dict(os.environ, {"WINEPREFIX": str(prefix)}):
            data = web_gui._game_data(entry)
            self.assertTrue(data["has_prefix"])
            self.assertTrue(data["has_spicecfg"])
            custom.unlink()
            custom.symlink_to(self.game / "settings.xml")
            (self.game / "settings.xml").write_text("<games/>")
            self.assertFalse(web_gui._game_data(entry)["has_spicecfg"])
        with mock.patch.dict(os.environ, {"WINEPREFIX": self.path}):
            (self.game / "user.reg").touch()
            self.assertFalse(web_gui._game_data(entry)["has_prefix"])

    def test_own_proton_prefix_has_its_settings_before_the_first_launch(self):
        entry = config.GameEntry(self.path, "Cabinet")
        prefix = self.root / "pfx"
        xml = prefix / "drive_c/users/steamuser/AppData/Roaming/spicetools.xml"
        xml.parent.mkdir(parents=True)
        xml.write_text("<games/>")
        (prefix / "user.reg").touch()
        config.save_game_config(self.state, config.GameConfig(wine_prefix=str(prefix)))
        data = web_gui._game_data(entry)
        self.assertTrue(data["has_prefix"])
        self.assertTrue(data["has_spicecfg"])
        cli.share_user_folder(prefix, io.StringIO())
        self.assertNotEqual(game.spicecfg_path(self.game, prefix, None), xml)
        self.assertTrue(web_gui._game_data(entry)["has_spicecfg"])


class ServerTests(IsolatedLibrary):
    def setUp(self):
        super().setUp()
        for module in ("runtime_setup", "diagnostics", "shortcuts"):
            self.stack.enter_context(mock.patch.object(web_gui, module, None))
        self.stack.enter_context(mock.patch.object(display, "list_monitors", return_value={
            "DP-1": display.Monitor(1920, 1080, 0, 0, 119.98),
            "HDMI-1": display.Monitor(1280, 720, 1920, 0, 60),
        }))
        self.server = web_gui.LauncherServer()
        self.open_ui = self.stack.enter_context(mock.patch.object(web_gui, "open_ui_window"))
        self.stack.enter_context(mock.patch.object(web_gui, "LauncherServer", return_value=self.server))
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.thread = threading.Thread(target=web_gui.serve_gui, kwargs={"open_browser": False}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())

    def request(self, route, data=None, *, status=200, auth=True, **headers):
        if auth:
            headers.setdefault("X-Spice2Tux-Token", self.server.state.token)
        if isinstance(data, (dict, list)):
            data = json.dumps(data)
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection(*self.server.server_address, timeout=4)
        try:
            connection.request("GET" if data is None else "POST", route, data, headers)
            response = connection.getresponse()
            body = response.read().decode()
            self.assertEqual(response.status, status, body[:300])
            if response.getheader("Content-Type").startswith("text/html"):
                return response.headers, body
            return json.loads(body)
        finally:
            connection.close()

    def post_game(self, endpoint, status=200, **options):
        return self.request("/api/games/" + endpoint, {"path": self.path, **options}, status=status)

    def log(self):
        return self.request("/api/games/log?" + urlencode({"path": self.path}))

    def mock_spice2x_download(self):
        self.stack.enter_context(mock.patch.object(web_gui, "runtime_setup", runtime_setup))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as files:
            files.writestr("spice64.exe", PE64)
            files.writestr("spice.exe", PE86)
            files.writestr("spicecfg.exe", PE86 + b"config")
            for name in runtime_setup.NVIDIA_STUB_DLLS:
                files.writestr(f"stubs/64/{name}", PE64 + name.encode())
        archive.seek(0)
        release = {"tag_name": "26-12-21", "assets": [{
            "name": "spice2x-26-12-21.zip", "browser_download_url": "https://github.com/spice2x/spice2x-26-12-21.zip",
            "digest": "sha256:" + hashlib.sha256(archive.getvalue()).hexdigest(),
        }]}
        return self.stack.enter_context(mock.patch("urllib.request.urlopen", side_effect=[
            io.BytesIO(json.dumps([release]).encode()), archive,
        ]))

    def test_loopback_page_headers_and_session(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        headers, page = self.request("/", auth=False)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'self' 'unsafe-inline'; connect-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        nonce = re.search(r'<script nonce="([\w-]+)">', page).group(1)
        self.assertIn(f"script-src 'nonce-{nonce}';", headers["Content-Security-Policy"])
        self.assertNotIn(nonce, self.request("/")[1])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn(json.dumps(self.server.state.token), page)
        self.assertNotIn("__SPICE2TUX_TOKEN__", page)
        self.assertNotIn("innerHTML", page)
        self.assertNotRegex(page, r"(?i)<[^>]+\son\w+\s*=")
        ids = re.findall(r'\bid="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)), "An icon or control shadows another element's ID")
        for target in re.findall(r'(?:onClick|\$)\("([\w-]+)"', page):
            self.assertIn(target, ids)
        self.assertNotEqual(web_gui.LauncherState().token, self.server.state.token)
        self.assertIn("http://" + self.server.host + "/", self.output.getvalue())
        self.assertNotIn(self.server.state.token, self.output.getvalue())
        self.open_ui.assert_not_called()

    def test_the_page_has_one_place_for_each_thing(self):
        _, page = self.request("/")
        checks = page.split('id="checks"', 1)[1].split("</section>", 1)[0]
        for control in ("check-error", "checklist", "check", "report-toggle", "install-recommended", "report"):
            self.assertIn(f'id="{control}"', checks)
        settings = page.split('id="settings-panel"', 1)[1].split('id="logs-panel"', 1)[0]
        for control in ("settings", "copy-setup", "restore-setup", "shortcuts"):
            self.assertIn(f'id="{control}"', settings)
        logs = page.split('id="logs-panel"', 1)[1].split("</main>", 1)[0]
        for control in ("sessions", "log-status", "refresh", "copy", "open-logs", "log"):
            self.assertIn(f'id="{control}"', logs)
        self.assertCountEqual(re.findall(r'data-place="(\w+)"', page), ["menu", "desktop"])

    def test_guest_mode_does_not_claim_the_prop_server_wins(self):
        _, page = self.request("/")
        self.assertIn('name="guest"', page)
        self.assertNotIn("still takes priority", page)

    @unittest.skipUnless(NODE, "Node.js is needed to check the inline script")
    def test_inline_script_syntax(self):
        _, page = self.request("/")
        script = re.search(r'<script nonce="[\w-]+">(.*?)</script>', page, re.S).group(1)
        result = sp.run([NODE, "--check"], input=script, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_gui_script(self, body):
        """Exercise the actual event handlers with deterministic timers and no browser dependency."""
        _, page = self.request("/")
        script = page[page.index("const token ="):page.index("start().then(poll)")]
        harness = """
            import assert from "node:assert/strict";
            const tick = () => new Promise(resolve => setImmediate(resolve));
            const nodes = {}, timers = new Map(), events = {};
            const setTimeout = (fn, delay) => { timers.set(fn, delay); return fn; };
            const clearTimeout = fn => timers.delete(fn);
            const setInterval = (fn, delay) => { events[delay] = fn; };
            const addEventListener = (name, fn) => { events[name] = fn; };
            const window = {addEventListener, scrollTo() {}};
            const fetch = () => new Promise(() => {});  // Keeps the window connection open.
            class ResizeObserver { observe() {} }
            // Just enough of a page for the handlers. Buttons and dialogs behave like real ones.
            class Element {
                constructor(tag, props) {
                    this.classes = new Set();
                    Object.assign(this, {tag, hidden: false, disabled: false, className: "", dataset: {}, attributes: {}, options: [],
                                         children: [], own: "", isConnected: true, addEventListener,
                                         classList: {toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name)}}, props);
                }
                get textContent() { return this.own + this.children.map(item => item.textContent ?? item).join(""); }
                set textContent(text) { this.children = []; this.own = String(text); }
                get firstElementChild() {
                    if (!this.children.length) this.children.push(new Element("use"));
                    return this.children[0];
                }
                get offsetParent() { return this.hidden || this.parent?.hidden ? null : {}; }
                append(...items) { this.children.push(...items); }
                replaceChildren(...items) { this.own = ""; this.children = items; if (this.tag === "select") this.options = items; }
                setAttribute(key, value) { this.attributes[key] = value; }
                getAttribute(key) { return this.attributes[key] ?? null; }
                hasAttribute(key) { return key in this.attributes; }
                removeAttribute(key) { delete this.attributes[key]; }
                toggleAttribute(key, on) { if (on) this.attributes[key] = ""; else delete this.attributes[key]; }
                closest() { return this.label ??= new Element("label"); }
                contains(item) { return item === this || this.children.some(child => child.contains?.(item)); }
                querySelector() { return null; }
                scrollIntoView() {}
                remove() {}
                focus() { document.activeElement = this; }
                select() {}
                showModal() { this.open = true; }
                close(value) { if (value !== undefined) this.returnValue = value; this.open = false; this.onclose?.(); }
            }
            class Option extends Element {
                constructor(text, value) { super("option", {text, value}); }
            }
            const text = new Element("input", {type: "text", name: "note", value: "Cabinet"});
            const flags = new Element("input", {type: "text", name: "extra_spice_args", value: ""});
            const audio = new Element("select", {type: "select-one", name: "audio", value: "auto"});
            const preset = new Element("select", {type: "select-one", name: "audio_preset", value: "",
                                                  options: [new Option("Low latency (32 frames)", "low"), new Option("Balanced (64 frames)", "balanced")]});
            const aside = {};
            const document = {
                addEventListener, visibilityState: "visible", activeElement: null, body: new Element("body"),
                querySelector: tag => tag === "aside" ? aside : null,
                querySelectorAll: selector => selector === "#settings [name]" ? [text, flags, audio] : [],
                createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
                getElementById: id => nodes[id] ??= new Element(["copy-from", "offer-from"].includes(id) ? "select" : "div", {id})
            };
            nodes.flags = flags;
            nodes.settings = new Element("form", {elements: {audio_preset: preset}});
        """
        setup = """
            selected = {path: "/game #1", name: "Cabinet", config: {}, model: "LDJ"};
            games = [selected];
            const realUpdateStatus = updateStatus;
            renderLibrary = showTitle = updateSettings = updateStatus = updateAdvancedBadge = () => {};
            // Everything the open game shows right now, by id.
            const visible = (...ids) => ids.filter(id => !$(id).hidden).join(" ");
            const ready = {result: {status: "ready", items: [{id: "wine", label: "Wine", status: "ok"}]}};
            const playable = () => {
                updateStatus = realUpdateStatus;
                Object.assign(selected, {has_spice_exe: true, has_spicecfg: true, has_prefix: true});
                reports.set(selected.path, ready);
                updateStatus();
            };
        """
        result = sp.run([NODE, "--input-type=module"], input=harness + script + setup + body,
                        capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(NODE, "Node.js is needed to draw the library")
    def test_every_game_looks_the_same_in_the_library(self):
        _, page = self.request("/")
        draw = page[page.index("function icon(name)"):page.index("function showInLibrary(")]
        result = sp.run([NODE, "--input-type=module"], input="""
            import assert from "node:assert/strict";
            const element = tag => ({tag, items: [], append(...items) { this.items.push(...items); }, setAttribute() {},
                                     replaceChildren(...items) { this.items = items; }, classList: {toggle() {}}});
            const document = {createElement: element, createElementNS: (_, tag) => element(tag)};
            const library = element("nav");
            Object.assign(library, {querySelector: () => null, children: library.items});
            const $ = id => id === "library" ? library : {}, running = new Set();
            const selected = null, marked = new Set(), drag = null;
            const games = [["SOUND VOLTEX", "KFC", "/a/sdvx"], ["Polaris Chord", "XIF", "/a/pchord"], ["Mine", "", "/a/x"],
                           ["jubeat", "L44", "/a/one"], ["jubeat", "L44", "/b/two", "2015000000"]].map(([name, model, path, date_code]) => ({name, model, path, date_code}));
        """ + draw + """
            renderLibrary();
            const rows = library.items.map(({items: [tile, text]}) => [tile.className, tile.items[0].tag, ...text.items.map(i => i.textContent)]);
            assert.deepEqual(rows, [["tile", "svg", "SOUND VOLTEX", "KFC"], ["tile", "svg", "Polaris Chord", "XIF"],
                                    ["tile", "svg", "Mine", "No game code"],
                                    ["tile", "svg", "jubeat", "L44 · a/one"], ["tile", "svg", "jubeat", "L44 - 2015000000 · b/two"]]);
        """, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the library")
    def test_games_are_selected_and_moved_like_files(self):
        _, page = self.request("/")
        code = page[page.index("function setMarked("):page.index('$("library").onkeydown')]
        result = sp.run([NODE, "--input-type=module"], input="""
            import assert from "node:assert/strict";
            let games = [..."abcde"].map(path => ({path})), selected = games[0], anchor = "a", toast = () => {};
            const marked = new Set("a"), saved = [], renderLibrary = () => {}, flushSettings = async () => true;
            const selectGame = game => { selected = game; };
            const api = async (route, data) => { saved.push([route, data.paths.join("")]); };
        """ + code + """
            const click = async (path, keys, marks, open) => {
                await markGame(games.find(game => game.path === path), keys);
                assert.equal([...marked].sort().join(""), marks);
                assert.equal(selected.path, open);
            };
            const ctrlKey = true, shiftKey = true;
            await click("b", {}, "b", "b");
            await click("d", {ctrlKey}, "bd", "b");
            await click("e", {shiftKey}, "de", "e");
            await click("b", {shiftKey}, "bcd", "b");
            await click("e", {ctrlKey}, "bcde", "b");
            await click("b", {ctrlKey}, "cde", "c");
            await click("a", {shiftKey, ctrlKey}, "abcde", "c");
            await click("d", {}, "d", "d");
            await click("d", {ctrlKey}, "d", "d");  // One game always stays open.

            const move = (paths, index, order) => {
                moveGames(new Set(paths), index);
                assert.equal(games.map(game => game.path).join(""), order);
            };
            move("a", 5, "bcdea");
            move("a", 0, "abcde");
            move("bd", 5, "acebd");
            move("ae", 2, "caebd");
            move("ae", 1, "caebd");  // Dropped where it already is, so there's nothing to save.
            await orderSave;
            assert.deepEqual(saved, ["bcdea", "abcde", "acebd", "caebd"].map(order => ["games/reorder", order]));
        """, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the library")
    def test_adding_a_game_again_keeps_its_place_and_the_open_game(self):
        self.run_gui_script("""
            nodes.picker = {close() {}};
            nodes.library = {children: [], addEventListener};
            toast = () => {};
            selectGame = game => { selected = game; };
            flushSettings = async () => true;
            games = ["/a", "/b"].map(path => ({path}));
            api = async (route, {path}) => ({path: path.replace("/link", "")});
            await addGames(["/a"]);
            assert.equal(games.map(game => game.path).join(), "/a,/b");
            // A folder and a link to it are one game.
            await addGames(["/c", "/link/c"]);
            assert.equal(games.map(game => game.path).join(), "/a,/b,/c");
            assert.ok(games.includes(selected));
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the library")
    def test_renaming_a_game_in_its_title(self):
        self.run_gui_script("""
            const saved = [];
            api = async (route, data) => { saved.push([route, data]); return {name: data.config.name || "Automatic"}; };
            const rename = async (value, key) => {
                startRename();
                const field = document.activeElement;
                assert.equal(field.value, selected.name);
                assert.ok($("rename").hidden);
                field.value = value;
                if (key) field.onkeydown({key, preventDefault() {}});
                else field.onblur();
                field.onblur?.();  // The field also loses the focus when it's removed.
                await tick();
                assert.ok(!$("rename").hidden);
            };
            await rename("Mine", "Escape");
            await rename(" Cabinet ", "Enter");  // Nothing changed.
            assert.deepEqual(saved, []);
            await rename("Mine", "Enter");
            assert.equal(document.activeElement, $("rename"));
            assert.equal(selected.name, "Mine");
            await rename("");  // An empty name goes back to the automatic one.
            assert.equal(selected.name, "Automatic");
            startRename();  // The folder disappears in the meantime.
            selected.folder_missing = true;
            document.activeElement.onblur();
            assert.ok($("rename").hidden);
            selected.folder_missing = false;
            assert.deepEqual(saved, ["Mine", ""].map(name => ["games/config", {path: selected.path, config: {name}}]));
            assert.ok(!("name" in pendingConfig()));
            api = async () => { throw new Error("Read-only"); };
            await rename("Other", "Enter");
            assert.equal(selected.name, "Automatic");
            assert.equal($("message").textContent, "Read-only");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the library")
    def test_removing_several_games_keeps_the_ones_that_failed(self):
        self.run_gui_script("""
            const notices = [];
            const remove = async (list, answer) => {
                const removing = removeGames(list);
                $(answer).onclick();
                await removing;
            };
            toast = () => {};
            notice = (title, message) => notices.push(message);
            selectGame = game => { selected = game; };
            flushSettings = async () => true;
            games = [..."abcd"].map(path => ({path, name: path.toUpperCase()}));
            selected = games[1];
            api = async (route, {path}) => { if (path === "c") throw new Error("Running."); };
            await remove(games.slice(1, 3), "remove-cancel");
            assert.equal(games.length, 4);
            await remove(games.slice(1, 3), "remove-confirm");
            assert.equal($("remove-title").textContent, "Remove 2 games?");
            assert.equal($("remove-names").textContent, "B\\nC");
            assert.equal(games.map(game => game.path).join(""), "acd");
            assert.equal(selected.path, "c");
            assert.deepEqual(notices, ["C\\nRunning."]);
            api = async () => {};
            await remove([...games], "remove-confirm");
            assert.equal(selected, undefined);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the sidebar")
    def test_sidebar_resize_and_reset(self):
        self.run_gui_script("""
            let width = 250;
            const saved = [], style = {
                setProperty: (_, value) => { width = Math.max(212, parseInt(value)); },
                removeProperty: () => { width = 250; }
            };
            document.documentElement = {style};
            Object.defineProperty(sidebar, "offsetWidth", {get: () => width});
            const splitter = $("splitter");
            Object.assign(splitter, {setAttribute(name, value) { this[name] = value; }, setPointerCapture() {}});
            api = async (route, data) => { saved.push(data.width); };
            const event = {button: 0, clientX: 250, preventDefault() {}};
            splitter.onpointerdown(event);
            splitter.onpointermove({clientX: 0});  // All the way to the left stays narrow.
            splitter.onlostpointercapture();
            await tick();
            assert.equal(splitter["aria-valuenow"], 212);
            // A reset wins over a key press that hasn't been saved yet.
            splitter.onkeydown({...event, key: "ArrowRight"});
            splitter.ondblclick();
            await tick();
            assert.deepEqual(saved, [212, 0]);
            assert.equal(timers.size, 0);
            assert.equal(splitter["aria-valuenow"], 250);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise auto-save")
    def test_auto_save_debounce_flags_and_serialized_flush(self):
        self.run_gui_script("""
            const form = $("settings"), writes = [], checks = [];
            checkSetup = options => checks.push(options);
            api = async (route, data) => {
                assert.equal(route, "games/config");
                writes.push(data.config);
                return {note: data.config.note};
            };
            const type = (target, value) => { target.value = value; form.oninput({target}); };
            type(text, "A");
            type(text, "Arcade");
            assert.deepEqual([...timers.values()], [450]);
            assert.equal(writes.length, 0);
            await saveTimer();
            assert.equal(writes[0].note, "Arcade");
            assert.equal($("save-status").textContent, "Saved");

            type(flags, '-k "unfinished');
            events.blur({target: flags});
            assert.equal($("flags-error").hidden, false);
            assert.equal($("save-status").textContent, flagsUnsaved);
            await tick();
            assert.equal(writes.length, 1);
            // Other settings still save, without the unfinished flags.
            audio.value = "wasapi";
            form.onchange({target: audio});
            await tick();
            assert.equal(writes.length, 2);
            assert.equal(writes[1].audio, "wasapi");
            assert.ok(!("extra_spice_args" in writes[1]));
            assert.equal($("save-status").textContent, flagsUnsaved);
            flags.focus = () => {};
            assert.equal(await flushSettings(), false);  // Play and Configure still wait.
            assert.equal($("advanced-settings").open, true);
            writes.pop();
            checks.pop();
            type(flags, '-k "a b"');
            events.blur({target: flags});
            assert.equal(writes[1].extra_spice_args, '-k "a b"');
            await tick();
            Object.assign($("autoorientation"), {type: "select-one", value: "1"});
            form.onchange({target: $("autoorientation")});
            assert.equal(writes[2].extra_spice_args, '-k "a b" -autoorientation 1');
            await tick();
            audio.value = "pipewire";
            form.onchange({target: audio});
            assert.equal(writes[3].audio, "pipewire");
            await tick();
            assert.equal(checks.length, 4);
            assert.ok(checks.every(options => options.silent));
            flags.label = null;  // Without the message from before.
            flags.setSelectionRange = () => {};
            await applyPickedScript(flags, "/a/script.sh", selected);
            assert.equal(flags.label?.children[0].children.at(-1).textContent, "Saved");  // Next to what changed.
            writes.pop();

            let finish;
            api = (route, data) => new Promise(resolve => {
                writes.push(data.config);
                finish = () => resolve({note: data.config.note});
            });
            type(text, "First");
            events.keydown({key: "s", metaKey: true, preventDefault() {}});
            assert.equal($("save-status").textContent, "Saving…");
            type(text, "Second");
            const leaving = flushSettings({leaving: true});
            assert.equal(writes.length, 5);
            finish();
            await tick();
            assert.equal(writes[5].note, "Second");
            finish();
            assert.ok(await leaving);
            assert.equal(selected.note, "Second");
            assert.equal(writes.length, 6);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the final save")
    def test_closing_the_window_saves_pending_text_once(self):
        self.run_gui_script("""
            const calls = [];
            api = async (...args) => { calls.push(args); };
            events.pagehide();
            assert.equal(calls.length, 0);
            text.value = "Last edit";
            $("settings").oninput({target: text});
            events.pagehide();
            assert.equal(calls.length, 1);
            const [route, data, options] = calls[0];
            assert.equal(route, "games/config");
            assert.equal(data.path, selected.path);
            assert.equal(data.config.note, "Last edit");
            assert.equal(options.keepalive, true);
            assert.equal(timers.size, 0);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise live setup checks")
    def test_live_sync_is_visible_only_and_preserves_checklist_during_silent_check(self):
        self.run_gui_script("""
            const calls = [], progress = [];
            let fingerprint = "first", finish;
            updateStatus = () => {
                const pending = reports.get(selected.path)?.pending;
                if (pending !== undefined && pending !== progress.at(-1)) progress.push(pending);
            };
            api = async route => {
                calls.push(route);
                if (route.startsWith("games/fingerprint?")) return {fingerprint};
                if (route.startsWith("games/info?")) return {has_spice_exe: fingerprint === "first"};
                return new Promise(resolve => { finish = resolve; });
            };
            document.visibilityState = "hidden";
            await events[3000]();
            events.focus();
            document.visibilityState = "visible";
            fixProgress = "Installing";
            await syncSetup();
            fixProgress = "";
            selected.saving = true;
            await syncSetup();
            selected.saving = false;
            assert.deepEqual(calls, []);
            events.visibilitychange();
            events.focus();
            await tick();
            assert.deepEqual(calls, ["games/fingerprint?path=%2Fgame%20%231",
                                     "games/info?path=%2Fgame%20%231", "games/check"]);
            finish({status: "ready"});
            await tick();
            assert.deepEqual(progress, [true, false]);
            await events[3000]();
            assert.equal(calls.length, 4);
            fingerprint = "second";
            const checking = syncSetup();
            await tick();
            assert.equal(selected.has_spice_exe, false);
            assert.equal(reports.get(selected.path).result.status, "ready");
            assert.deepEqual(progress, [true, false]);
            finish({status: "blocking"});
            await checking;
            assert.deepEqual(progress, [true, false]);
            assert.equal(reports.get(selected.path).result.status, "blocking");
            const manual = checkSetup({refresh: true});
            await tick();
            assert.equal(progress.at(-1), true);
            finish({status: "ready"});
            await manual;
            assert.equal(progress.at(-1), false);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise save failures")
    def test_failed_save_keeps_edits_and_blocks_launch_until_retry(self):
        self.run_gui_script("""
            const calls = [];
            checkSetup = () => {};
            api = async (route, data) => {
                calls.push(route);
                if (calls.length === 1) throw Error("Read-only file system");
                if (route === "games/config") return {note: data.config.note};
            };
            text.value = "My game";
            $("settings").oninput({target: text});
            await launch("cfg");
            assert.deepEqual(calls, ["games/config"]);
            assert.match($("save-status").textContent, /Not saved/);
            assert.equal(text.value, "My game");
            await launch("cfg");
            assert.deepEqual(calls, ["games/config", "games/config", "games/launch"]);
            assert.equal(selected.note, "My game");
        """)

    def test_settings_sections_and_config_fields(self):
        _, page = self.request("/")
        settings = page.split('id="settings">', 1)[1].split("</form>", 1)[0]
        common, advanced = settings.split('<details id="advanced-settings">')
        self.assertCountEqual(re.findall(r'name="(\w+)"', common), [
            "controller_mode", "audio_preset", "panel", "main_refresh", "sub_refresh",
        ])
        self.assertCountEqual(re.findall(r'name="(\w+)"', advanced), [
            "audio", "gpu_profile", "keep_refresh", "guest", "fps",
            "wine_effects", "wine_keysounds", "no_frame_pacing", "extra_spice_args", "pre_launch", "post_exit", "wine",
        ])
        self.assertIn('id="save-status"', page)
        for obsolete in ('id="save"', 'id="dirty"', "Save Settings", "Unsaved changes",
                         "Discard your unsaved settings?", "Settings saved."):
            self.assertNotIn(obsolete, page)
        # Options spicecfg already has don't get a second switch here.
        for control in ("scard", "iidxtdj"):
            self.assertNotIn(f'id="{control}"', page)
        for control in ("autoorientation", "audio-default"):
            self.assertIn(f'id="{control}"', common)
        orientation = common.split('id="autoorientation">', 1)[1].split("</select>", 1)[0]
        self.assertEqual(re.findall(r'value="(\d*)"', orientation), ["", "0", "1", "2", "3"])
        for text in ("Advanced", "Customized", "System default", "Extra spice2x flags"):
            self.assertIn(text, advanced)
        self.assertNotIn("Quick add", page)
        self.assertNotIn("data-flag", page)

    def test_configure_copy(self):
        _, page = self.request("/")
        welcome = page.split('id="welcome"', 1)[1].split("</section>", 1)[0]
        self.assertIn("<b>Configure and play</b>Set up your controls in spicecfg, then press Play.", welcome)
        self.assertRegex(page, r'<button id="cfg"[^>]*>.*?</svg>Configure</button>')
        for old in ("Configure Controls", "Map controls", "Controls saved"):
            self.assertNotIn(old, page)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the readiness steps")
    def test_play_is_the_red_button_unless_something_is_missing(self):
        self.run_gui_script("""
            updateStatus = realUpdateStatus;
            for (const action of installActions) capabilities[fixes[action].cap] = true;
            const buttons = () => visible("locate", "install-all", "play", "stop") + ($("play").disabled ? "" : " on");
            const show = (status, items = []) => {
                reports.set(selected.path, {result: {status, items}});
                updateStatus();
                return buttons();
            };
            updateStatus();
            assert.equal(buttons(), "play");
            assert.equal($("status-text").textContent, "Checking your setup…");
            const missing = {id: "dxvk", label: "DXVK", status: "blocking", action: "install-dxvk", action_label: "Install"};
            selected.has_spice_exe = true;
            assert.equal(show("blocking", [missing]), "install-all");
            assert.equal($("status-text").textContent, "1 thing to install first");
            assert.equal($("install-label").textContent, "Install");
            assert.equal(visible("checks", "check-tools", "hint", "details"), "checks");
            assert.ok(!$("status-icon").hasAttribute("hidden"));
            // The launcher can't do this one, so there's a way to check again.
            assert.equal(show("blocking", [{id: "wine", label: "Wine", status: "blocking", command: "pacman"}]), "play");
            assert.equal($("status-text").textContent, "1 thing to fix first");
            assert.equal(visible("checks", "check-tools"), "checks check-tools");
            // With only one of two installable, there's nothing to install "all" of.
            assert.equal(show("blocking", [missing, {id: "wine", label: "Wine", status: "blocking", command: "pacman"}]), "install-all");
            assert.equal($("install-label").textContent, "Install");
            assert.equal($("status-text").textContent, "2 things to fix first");
            reports.set(selected.path, {error: "The drive is gone."});
            updateStatus();
            assert.equal(visible("checks", "details"), "checks");
            assert.equal($("status-text").textContent, "Couldn’t check your setup");
            assert.equal($("check-error").textContent, "The drive is gone.");

            // It isn't configured yet, but that doesn't keep anyone from playing.
            assert.equal(show("ready", [{...missing, status: "ok"}]), "play on");
            assert.equal(visible("hint", "details", "checks"), "hint details");
            assert.equal($("details-label").textContent, "Details");
            $("details").onclick();  // Change Version is still one click away.
            assert.equal(visible("hint", "checks"), "hint checks");
            $("details").onclick();
            const sent = [];
            api = async (...args) => { sent.push(args); return {hidden_hints: ["configure"]}; };
            $("hint-dismiss").parent = $("hint");
            $("hint-dismiss").focus();
            await $("hint-dismiss").onclick();
            assert.deepEqual(sent, [["games/hide-hint", {path: selected.path, hint: "configure"}]]);
            assert.equal(visible("hint", "details"), "details");
            assert.equal($("details-label").textContent, "Ready to play");
            assert.equal(document.activeElement, $("details"));
            assert.equal(show("recommended", [{...missing, status: "recommended"}]), "play on");
            assert.equal($("details-count").textContent, "1 recommended");
            $("details").onclick();
            fixProgress = "Installing DXVK…";  // The open checklist stays while something installs.
            updateStatus();
            assert.ok(!$("checks").hidden);
            fixProgress = "";
            $("details").onclick();

            running.add(selected.path);
            updateStatus();
            assert.equal(buttons(), "stop on");
            assert.equal(visible("hint", "details", "checks"), "");
            running.clear();
            selected.has_spice_exe = false;  // Someone deleted it since the last check.
            updateStatus();
            assert.equal(buttons(), "play");
            assert.equal($("status-text").textContent, "1 thing to fix first");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the install button")
    def test_one_button_installs_everything_that_is_missing(self):
        self.run_gui_script("""
            updateStatus = realUpdateStatus;
            perform = (button, task) => task();
            let installed;
            runFixes = actions => installed = actions;
            selected.has_spice_exe = true;
            for (const action of installActions) capabilities[fixes[action].cap] = true;
            const show = (id, statuses) => {
                const items = Object.entries(statuses).map(([id, status]) => ({
                    id, label: id, status, action: "install-" + id, action_label: "Install"
                }));
                reports.set(selected.path, {result: {items, status: ""}});
                updateStatus();
                if ($(id).hidden) return null;
                $(id).onclick();
                return installed.join(" ");
            };
            assert.equal(show("install-all", {directx: "blocking", dxvk: "blocking", spice2x: "blocking"}),
                "install-spice2x install-dxvk install-directx");
            assert.equal($("install-label").textContent, "Install All");
            assert.equal($("status-text").textContent, "3 things to install first");
            assert.equal(show("install-all", {spice2x: "ok", dxvk: "blocking", directx: "recommended"}), "install-dxvk");
            assert.equal($("checklist").children.length, 1);  // Only what's needed is in the way.
            assert.equal(show("install-all", {dxvk: "recommended", directx: "recommended"}), null);
            assert.equal(show("install-recommended", {dxvk: "recommended", directx: "recommended"}), "install-dxvk install-directx");
            assert.equal(show("install-recommended", {dxvk: "recommended", directx: "ok"}), null);  // It has its own button.
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the JavaScript flag editor")
    def test_flag_edits_preserve_shell_arguments(self):
        _, page = self.request("/")
        helpers = page[page.index("function parseFlags("):page.index("function syncFlagControls(")]
        other = r"""-k "Driver file.dll" -windowpos -1920,0 'a -scard b' -k file\ name.dll ''"""
        flags = other + r""" -scard '-scard' -iidx"tdj" -autoorientation '0' -sp2x-autoorientation 3"""
        script = helpers + """
            const args = parseFlags(process.argv[1]);
            const rotated = setFlag(args, "autoorientation", "1");
            const reset = setFlag(parseFlags(rotated), "autoorientation", "");
            const added = setFlag(parseFlags(reset), "autoorientation", "2");
            console.log(JSON.stringify([
                args.find(arg => arg.key === "autoorientation").rotation, rotated, reset,
                setFlag(parseFlags(added), "autoorientation", "2"), parseFlags('-k "unfinished')
            ]));
        """
        result = sp.run([NODE, "-e", script, "--", flags], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        rotation, rotated, reset, added, unfinished = json.loads(result.stdout)
        self.assertEqual(rotation, "0")
        self.assertEqual(shlex.split(rotated), shlex.split(other) + [
            "-scard", "-scard", "-iidxtdj", "-autoorientation", "1",
        ])
        self.assertEqual(shlex.split(reset), shlex.split(other) + ["-scard", "-scard", "-iidxtdj"])
        self.assertEqual(added, reset + " -autoorientation 2")
        self.assertIsNone(unfinished)

    def test_reject_bad_host_origin_or_token(self):
        for host in ("localhost", "127.0.0.1", "127.0.0.1:0", self.server.host + ".example"):
            for route in ("/", "/api/state"):
                self.request(route, status=403, Host=host)
        self.request("/api/state", status=403, Origin="https://example.org")
        for route, data in (("/api/state", None), ("/api/fs/list", None),
                            ("/api/games/add", {"path": self.path}), ("/api/shutdown", {})):
            self.request(route, data, status=403, auth=False)
            self.request(route, data, status=403, **{"X-Spice2Tux-Token": "wrong"})
        self.request("/api/state?token=" + self.server.state.token, status=403, auth=False)
        state = self.request("/api/state", Origin="http://" + self.server.host)
        self.assertEqual(state["games"], [])
        self.assertEqual(state["running"], {})
        self.assertEqual(state["version"], cli.app_version())
        self.assertEqual(state["monitors"][1], {"name": "HDMI-1", "width": 1280, "height": 720, "refresh_hz": 60})

    def test_missing_and_duplicate_headers_are_rejected(self):
        host, token = self.server.host, self.server.state.token
        for hosts, tokens in (([], [token]), ([host, host], [token]), ([host], [token, token])):
            connection = HTTPConnection(*self.server.server_address, timeout=4)
            try:
                connection.putrequest("GET", "/api/state", skip_host=True)
                for value in hosts:
                    connection.putheader("Host", value)
                for value in tokens:
                    connection.putheader("X-Spice2Tux-Token", value)
                connection.endheaders()
                with connection.getresponse() as response:
                    self.assertEqual(response.status, 403)
            finally:
                connection.close()

    def test_bad_requests_and_size_limit(self):
        for body in (b"{", b"\xff", [], "null", 1000 * "[" + 1000 * "]"):
            self.request("/api/games/add", body, status=400)
        self.request("/api/games/add", {}, status=413, **{"Content-Length": "65537"})
        self.request("/api/games/add", {}, status=400, **{"Content-Length": "-1"})
        self.request("/api/games/add", {}, status=400, **{"Transfer-Encoding": "chunked"})
        self.request("/api/unknown", status=404)
        self.request("/api/games/unknown", {}, status=404)
        self.request("/api/shutdown", status=404)
        self.post_game("add", path=str(self.game / "missing"), status=400)
        self.post_game("add", path="", status=400)
        self.post_game("add", path=42, status=400)
        self.assertEqual(config.load_registry(), [])

    def test_state_detects_amdgpu_from_render_drivers_only(self):
        drm = self.root / "drm"
        amd = self.root / "amdgpu"
        intel = self.root / "i915"
        amd.mkdir()
        intel.mkdir()
        for node, driver in (("card0", amd), ("renderD128", intel)):
            device = drm / node / "device"
            device.mkdir(parents=True)
            (device / "driver").symlink_to(driver)
        with mock.patch.object(amdgpu, "Path", return_value=drm):
            self.assertFalse(self.request("/api/state")["has_amdgpu"])
            device = drm / "renderD129/device"
            device.mkdir(parents=True)
            (device / "driver").symlink_to(amd)
            self.assertTrue(self.request("/api/state")["has_amdgpu"])
            with mock.patch.object(Path, "resolve", side_effect=PermissionError):
                self.assertFalse(amdgpu.has_amdgpu())

    def test_settings_metadata_uses_detected_audio_profile(self):
        self.post_game("add")
        generic = self.post_game("config", config={"extra_spice_args": "-ea"})
        self.assertEqual(generic["default_audio_buffer"], "")
        self.assertEqual((generic["auto_refresh"], generic["has_subscreen"]), (None, False))
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>LDJ</model></soft></ea3>")
        (self.game / "bm2dx.dll").touch()
        (self.game / "libaio.dll").touch()
        iidx = self.post_game("config", config={"extra_spice_args": "-ea -iidxtdj", "audio_preset": "safe"})
        self.assertEqual(iidx["default_audio_buffer"], "32")
        self.assertEqual((iidx["auto_refresh"], iidx["has_subscreen"]), (120, True))

    def test_library_and_settings_survive_removal_without_game_writes(self):
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>KFC</model><spec>H</spec></soft></ea3>")
        (self.game / "soundvoltex.dll").touch()
        (self.game / "spice64.exe").write_bytes(b"MZ")

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.game.rglob("*")}

        original = snapshot()
        config.save_game_config(self.state, config.GameConfig(wine="/opt/Wine runner"))
        entry = self.post_game("add")
        self.assertEqual(entry["path"], self.path)
        self.assertEqual(entry["name"], "SOUND VOLTEX")
        self.assertEqual((entry["model"], entry["profile"]), ("KFC", "KFC"))
        self.assertTrue(entry["has_spice_exe"])
        self.assertEqual(entry["default_audio_buffer"], "64")
        self.assertEqual(self.request("/api/state")["games"], [entry])
        settings = {
            "name": 'Cabinet <one> "A"', "audio": "wineasio", "audio_preset": "balanced",
            "controller_mode": "raw", "panel": "HDMI-1", "gpu_profile": "standard",
            "main_refresh": "60", "sub_refresh": "120",
            "keep_refresh": True, "fps": True, "guest": True, "wine_effects": True,
            "wine_keysounds": True, "no_frame_pacing": True,
            "extra_spice_args": """-scard   -k 'Driver file.dll' -windowpos -1920,0""",
        }
        updated = self.post_game("config", config=settings)
        settings["extra_spice_args"] = ["-scard", "-k", "Driver file.dll", "-windowpos", "-1920,0"]
        self.assertEqual(shlex.split(updated["flags"]), settings["extra_spice_args"])
        self.assertEqual(updated["config"], settings | {"wine": "/opt/Wine runner", "wine_prefix": "", "exe": "",
                                                        "pre_launch": "", "post_exit": ""})
        self.assertEqual(json.loads((self.state / "config.json").read_text()), updated["config"])
        self.assertEqual(config.load_registry()[0].name, settings["name"])
        self.assertEqual(self.request("/api/state")["games"], [updated])
        self.assertTrue(self.post_game("remove")["removed"])
        self.assertEqual(config.load_registry(), [])
        self.assertTrue((self.state / "config.json").exists())
        self.assertEqual(self.post_game("add"), updated)
        self.assertEqual(snapshot(), original)

    def test_invalid_settings_do_not_overwrite_saved_data(self):
        self.post_game("add")
        original = self.post_game("config", config={"fps": True, "extra_spice_args": ["-scard"]})
        for invalid in (
            None, [], {"unexpected": True}, {"audio": "invalid"}, {"audio_preset": "fast"},
            {"controller_mode": 1}, {"gpu_profile": []}, {"main_refresh": "75"}, {"sub_refresh": "auto"}, {"guest": 1}, {"panel": "DP-\0"},
            {"extra_spice_args": ["-k", 7]}, {"extra_spice_args": "'unclosed"},
            {"extra_spice_args": ["\0"]}, {"wine": "/bin/false"}, {"exe": "../file.exe"}, {"wine_prefix": "/tmp"},
            {"pre_launch": "'unclosed"}, {"post_exit": "/bin/true\0"}, {"pre_launch": 1},
        ):
            with self.subTest(invalid=invalid):
                response = self.post_game("config", status=400, config=invalid)
                if invalid == {"extra_spice_args": "'unclosed"}:
                    self.assertIn("Extra spice2x flags", response["error"])
                    self.assertIn("quotes", response["error"])
        self.assertEqual(self.request("/api/state")["games"], [original])

    def test_saved_prefix_is_used_and_cannot_be_changed_here(self):
        prefix = self.root / "own"
        (prefix / "drive_c").mkdir(parents=True)
        self.post_game("add")
        config.save_game_config(self.state, config.GameConfig(wine_prefix=str(prefix)))
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        before = self.request(route)
        (prefix / "user.reg").touch()
        self.assertNotEqual(self.request(route), before)
        updated = self.post_game("config", config={"fps": True, "wine_prefix": str(prefix)})
        self.assertTrue(updated["has_prefix"])
        self.assertEqual(updated["config"]["wine_prefix"], str(prefix))
        for value in ("", str(self.root)):
            self.post_game("config", status=400, config={"wine_prefix": value})
        config.save_game_config(self.state, config.GameConfig(wine_prefix=self.path))
        with mock.patch.object(sp, "Popen") as popen:
            self.post_game("launch", status=400)
            popen.assert_not_called()

    def test_scripts_can_be_edited_picked_and_fingerprinted_with_args(self):
        script = self.root / "my script.sh"
        script.touch()
        self.post_game("add")
        cmd = f"'{script}' --mode 'high res'"
        updated = self.post_game("config", config={"pre_launch": f"  {cmd}  ", "post_exit": "/opt/after --reset"})
        self.assertEqual(updated["config"]["pre_launch"], cmd)
        self.assertEqual(updated["config"]["post_exit"], "/opt/after --reset")
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        before = self.request(route)
        script.chmod(0o755)
        self.assertNotEqual(self.request(route), before)
        for bad in ("'unclosed", "/bin/true\0", 7, None):
            self.post_game("config", status=400, config={"fps": True, "pre_launch": bad})
        self.post_game("config", config={"pre_launch": "   ", "post_exit": ""})
        self.assertEqual(config.load_game_config(self.state), config.GameConfig())

        # Native picker tries kdialog, zenity, qarma, and falls back when none are available.
        with mock.patch.object(web_gui.shutil, "which", return_value=None):
            self.assertEqual(self.request("/api/games/pick-script", {"start": cmd}),
                             {"unsupported": True, "start": str(self.root)})
        with (mock.patch.object(web_gui.shutil, "which", side_effect=lambda name: "/usr/bin/" + name if name == "zenity" else None),
              mock.patch.object(sp, "run") as run):
            run.return_value = sp.CompletedProcess([], 0, str(script) + "\n")
            self.assertEqual(self.request("/api/games/pick-script", {"start": cmd}), {"path": str(script)})
            self.assertEqual(run.call_args.args[0], ["/usr/bin/zenity", "--file-selection", f"--filename={self.root}/"])
            run.return_value = sp.CompletedProcess([], 1)
            self.assertEqual(self.request("/api/games/pick-script", {"start": ""}), {"path": ""})

        # Built-in DE-agnostic file browser lists folders and files with executable status.
        plain = self.root / "notes.txt"
        plain.touch()
        listing = self.request("/api/fs/files?" + urlencode({"path": str(self.root)}))
        self.assertEqual(listing["path"], str(self.root))
        files = {item["name"]: item for item in listing["files"]}
        self.assertTrue(files["my script.sh"]["executable"])
        self.assertFalse(files["notes.txt"]["executable"])
        self.assertEqual(self.request("/api/fs/files?" + urlencode({"path": str(script)})), {"file": str(script)})
        self.request("/api/fs/files?" + urlencode({"path": str(self.root / "missing")}), status=400)

    @unittest.skipUnless(NODE, "Node.js is needed to test script fields")
    def test_script_fields_and_quoting_in_gui(self):
        _, page = self.request("/")
        for marker in ('id="pre-launch"', 'id="post-exit"', 'id="pick-pre-launch"', 'id="pick-post-exit"', 'id="script-picker"'):
            self.assertIn(marker, page)
        code = page[page.index("function parseFlags("):page.index("const wineLabel")]
        result = sp.run([NODE, "--input-type=module"], input="""
            import assert from "node:assert/strict";
            const nodes = {}, selected = {model: "KFC", series: "KFC", config: {}};
            const $ = id => nodes[id] ??= {value: "", checked: false, hidden: false, querySelector: () => null, closest: () => ({})};
            $("own-prefix").hidden = true;
            $("settings").elements = {
                audio: {value: "auto"}, wine: {value: ""}, gpu_profile: {value: "auto"},
                pre_launch: $("pre-launch"), post_exit: $("post-exit"),
            };
        """ + code + """
            assert.equal(quoteScriptPath("/opt/hook.sh"), "/opt/hook.sh");
            assert.equal(quoteScriptPath("/opt/my hook.sh"), "'/opt/my hook.sh'");
            assert.equal(quoteScriptPath("/opt/it's.sh"), "'/opt/it'\\\\''s.sh'");
            updateAdvancedBadge();
            assert.equal($("customized").hidden, true);
            $("pre-launch").value = "/opt/before.sh --mode 1";
            syncFlagControls();
            updateAdvancedBadge();
            assert.equal($("pre-launch-error").hidden, true);
            assert.equal($("customized").hidden, false);
            $("post-exit").value = "'unclosed";
            syncFlagControls();
            assert.equal($("post-exit-error").hidden, false);
            assert.equal(invalidCommandField().input, $("post-exit"));
        """, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wine_choice_is_limited_to_found_versions(self):
        route = "/api/wine/versions?" + urlencode({"path": self.path})
        self.request(route, status=501)
        found = self.root / "GE-Proton10-4/files/bin/wine"
        broken = self.root / "broken/bin/wine"
        runners = [runtime_setup.WineRunner(found, "wine-10.4", (10, 4), "Heroic"),
                   runtime_setup.WineRunner(broken, "", None, "Lutris")]
        entry = {"path": str(found), "name": "GE-Proton10-4", "version": "10.4", "source": "Heroic", "missing": False}
        with (mock.patch.object(web_gui, "runtime_setup", runtime_setup),
              mock.patch.object(runtime_setup, "discover_wine_runners", return_value=runners)):
            self.request(route, auth=False, status=403)
            self.request(route, status=404)
            self.post_game("add")
            self.assertEqual(self.request(route), {"versions": [entry], "automatic": entry})
            for path in (str(broken), "/bin/false", "GE-Proton10-4", 1, []):
                self.post_game("config", status=400, config={"wine": path})
            self.assertEqual(self.post_game("config", config={"wine": str(found)})["config"]["wine"], str(found))
            runners.pop(0)  # Uninstalled since it was chosen
            result = self.request(route)
            self.assertEqual(result["versions"], [
                {"path": str(found), "name": str(found), "version": "", "source": "", "missing": True}])
            self.assertEqual(self.post_game("config", config={"wine": str(found), "fps": True})["config"]["wine"],
                             str(found))
            self.assertEqual(self.post_game("config", config={"wine": ""})["config"]["wine"], "")

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the Wine list")
    def test_wine_list_keeps_the_saved_choice(self):
        self.run_gui_script("""
            globalThis.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
            const select = $("wine");
            Object.assign(select, {value: "", options: [], add(option) { this.options.push(option); },
                                   replaceChildren(...options) { this.options = options; }});
            const labels = () => select.options.map(option => option.text);
            const version = (path, source, missing = false) =>
                ({path, name: path === "/gone" ? path : "GE", version: missing ? "" : "10.4", source, missing});
            const game = selected;
            game.config = {wine: "/b"};
            showWine(game, game.config.wine);
            assert.deepEqual(labels(), ["Automatic", "/b"]);
            assert.equal(select.value, "/b");
            capabilities.can_choose_wine = true;
            const automatic = {name: "System Wine", version: "11.0"};
            api = async () => ({versions: [version("/a", "Lutris"), version("/b", "Heroic")], automatic});
            await loadWine(game);
            assert.deepEqual(labels(), ["Automatic (System Wine · 11.0)", "GE · 10.4 (Lutris)", "GE · 10.4 (Heroic)"]);
            assert.equal(select.value, "/b");
            select.value = "";  // Chosen while the list was loading again
            await loadWine(game);
            assert.equal(select.value, "");
            game.config = {wine: "/gone"};
            select.value = "/gone";
            api = async () => ({versions: [version("/gone", "", true)], automatic});
            await loadWine(game);
            assert.equal(labels()[1], "/gone (missing)");
            api = async () => { throw new Error("offline"); };
            await loadWine(game);
            assert.equal(select.value, "/gone");
        """)

    def test_fingerprint_requires_auth_and_current_registration(self):
        endpoint = "/api/games/fingerprint"
        route = endpoint + "?" + urlencode({"path": self.path})
        self.request(route, auth=False, status=403)
        self.request(route, status=403, **{"X-Spice2Tux-Token": "invalid"})
        for query in ("", "?path=", "?path=%00", "?path=~nonexistent-spice2tux-user/game"):
            self.request(endpoint + query, status=400)
        self.request(route, status=404)
        self.assertFalse(config.data_root().exists())
        self.post_game("add")
        self.request(route)
        self.assertFalse(self.state.exists())
        self.assertFalse(config.runtime_dir().exists())
        self.assertEqual(list(self.game.iterdir()), [])
        self.post_game("remove")
        self.request(route, status=404)

    def test_fingerprint_polls_only_stat_until_launcher_metadata_changes(self):
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        self.post_game("add")
        initial = self.request(route)
        with mock.patch.object(config, "_read_json", side_effect=AssertionError("unexpected read")):
            self.assertEqual(self.request(route), initial)
            (self.game / "spice64.exe").touch()
            self.assertNotEqual(self.request(route), initial)
        config.save_game_config(self.state, config.GameConfig(exe="custom.exe"))
        exe = self.game / "custom.exe"
        exe.touch()
        custom = self.request(route)
        exe.write_bytes(b"updated")
        self.assertNotEqual(self.request(route), custom)
        config.remove_game(self.game)
        self.request(route, status=404)

    def test_fingerprint_tracks_files_and_directories_without_probes_or_writes(self):
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        config.save_game_config(self.state, config.GameConfig(exe="custom.exe"))
        self.post_game("add")
        runtime = config.runtime_dir()
        (runtime / "dxvk").mkdir(parents=True)
        self.xml.parent.mkdir(parents=True)
        self.stack.enter_context(mock.patch.dict(os.environ, {"PCSCLITE_CSOCK_NAME": str(self.root / "pcsc")}))
        for module, name in ((cli, "inspect_setup"), (sp, "Popen"), (game, "resolve_game"),
                             (game, "detect_game_data"), (pcsc, "inspect"), (config, "_atomic_write")):
            probe = self.stack.enter_context(mock.patch.object(module, name, side_effect=AssertionError(name)))
            self.addCleanup(probe.assert_not_called)

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.rglob("*")}

        def fingerprint():
            before = snapshot()
            result = self.request(route)
            self.assertEqual(snapshot(), before)
            self.assertEqual(set(result), {"fingerprint", "folder_missing"})
            self.assertRegex(result["fingerprint"], "^[0-9a-f]+$")
            return result["fingerprint"]

        initial = fingerprint()
        self.assertEqual(fingerprint(), initial)
        # Hold the parent mtime constant to prove individual file markers are sampled.
        for path in (self.game / "spice64.exe", self.game / "spice.exe", self.game / "custom.exe",
                     self.game / "d3d9.dll", self.prefix / "user.reg", self.xml, runtime / "dxvk/d3d9.dll"):
            with self.subTest(path=path):
                parent_time = path.parent.stat().st_mtime_ns
                path.touch()
                os.utime(path.parent, ns=(parent_time, parent_time))
                created = fingerprint()
                self.assertNotEqual(created, initial)
                stamp = path.stat().st_mtime_ns
                path.write_bytes(b"updated")
                os.utime(path, ns=(stamp, stamp))
                resized = fingerprint()
                self.assertNotEqual(resized, created)
                os.utime(path, ns=(stamp, stamp + 1_000_000_000))
                self.assertNotEqual(fingerprint(), resized)
                path.unlink()
                os.utime(path.parent, ns=(parent_time, parent_time))
                self.assertEqual(fingerprint(), initial)

        for path in (self.game, self.game / "modules", self.game / "prop", runtime / "directx",
                     runtime / "lavfilters", runtime / "stubs64"):
            with self.subTest(path=path):
                path.mkdir(exist_ok=True)
                before = fingerprint()
                stamp = path.stat().st_mtime_ns
                os.utime(path, ns=(stamp, stamp + 1_000_000_000))
                self.assertNotEqual(fingerprint(), before)

        before = fingerprint()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(pcsc.default_socket()))
            self.assertNotEqual(fingerprint(), before)
        pcsc.default_socket().unlink()
        self.assertEqual(fingerprint(), before)

    def test_fingerprint_uses_wine_prefix_and_spicecfg_override(self):
        prefix = self.root / "shared"
        (prefix / "dosdevices/c:").mkdir(parents=True)
        self.post_game("add")
        self.post_game("config", config={"extra_spice_args": ["-cfgpath", r"C:\custom.xml"]})
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        with mock.patch.dict(os.environ, {"WINEPREFIX": str(prefix)}):
            before = self.request(route)
            (prefix / "dosdevices/c:/custom.xml").touch()
            self.assertNotEqual(self.request(route), before)

    def test_info_only_refreshes_registered_paths(self):
        route = "/api/games/info?" + urlencode({"path": self.path})
        self.request("/api/games/info", status=400)
        self.request(route, auth=False, status=403)
        self.request(route, status=404)
        self.assertFalse(config.data_root().exists())
        self.post_game("add")
        (self.game / "spice64.exe").touch()
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>KFC</model></soft></ea3>")
        updated = self.request(route)
        self.assertTrue(updated["has_spice_exe"])
        self.assertEqual(updated["model"], "KFC")
        self.assertEqual(self.request("/api/state")["games"], [updated])
        self.post_game("remove")
        self.request(route, status=404)
        self.assertEqual(config.load_registry(), [])

    def test_info_refreshes_iidx_profile_after_spicecfg_without_game_writes(self):
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>LDJ</model></soft></ea3>")
        for name in ("spice64.exe", "bm2dx.dll", "libaio.dll"):
            (self.game / name).touch()
        before = {p: p.read_bytes() if p.is_file() else None for p in self.game.rglob("*")}
        self.post_game("add")
        initial = self.post_game("config", config={"name": "Cabinet"})
        self.assertEqual((initial["model"], initial["profile"]), ("LDJ", "LDJ"))
        self.assertFalse(initial["has_spicecfg"])
        self.assertFalse(initial["has_prefix"])
        self.xml.parent.mkdir(parents=True)
        (self.prefix / "user.reg").touch()
        self.xml.write_text('<games><game name="Beatmania IIDX"><options>'
                            '<option name="sp2x-iidxtdjw" value="1"/></options></game></games>')
        route = "/api/games/info?" + urlencode({"path": self.path})
        updated = self.request(route)
        self.assertEqual(updated["name"], "Cabinet")
        self.assertEqual(updated["profile"], "LDJ")
        self.assertTrue(updated["has_prefix"])
        self.assertTrue(updated["has_spicecfg"])
        self.assertEqual(self.request("/api/state")["games"], [updated])
        with mock.patch.object(config, "_save_registry") as write:
            self.assertEqual(self.request(route), updated)
            write.assert_not_called()
        self.xml.write_text('<games><game name="Beatmania IIDX"/></games>')
        self.assertEqual(self.request(route)["profile"], "LDJ")
        self.assertEqual({p: p.read_bytes() if p.is_file() else None for p in self.game.rglob("*")}, before)

    def test_reject_data_runtime_and_prefix_inside_game(self):
        (self.root / "data").symlink_to(self.game)
        self.post_game("add", status=400)
        (self.root / "data").unlink()
        self.post_game("add")
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(self.game)
        self.post_game("config", config={"name": "New"}, status=400)
        self.state.unlink()
        with mock.patch.dict(os.environ, {"WINEPREFIX": self.path}), mock.patch.object(sp, "Popen") as popen:
            self.post_game("launch", status=400)
            popen.assert_not_called()
        with (mock.patch.dict(os.environ, {"SPICE2TUX_RUNTIME": self.path}),
              mock.patch.object(web_gui, "runtime_setup", mock.Mock()) as runtime):
            self.request("/api/actions/install-dxvk", {}, status=400)
            runtime.install_dxvk.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_folder_browser_default_path_special_characters_and_spice_detection(self):
        self.assertEqual(self.request("/api/fs/list")["path"], str(self.root))
        (self.game / "spice64.exe").touch()
        (self.game.parent / "notes.txt").touch()
        (self.game.parent / "empty").mkdir()
        contents = self.game.parent / "contents"
        (contents / "modules").mkdir(parents=True)
        (contents / "modules/SOUNDVOLTEX.DLL").write_bytes(PE64)
        listing = self.request("/api/fs/list?" + urlencode({"path": self.game.parent}))
        self.assertEqual(listing["parent"], str(self.root))
        self.assertFalse(listing["has_spice"])
        self.assertFalse(listing["has_game_data"])
        self.assertEqual(listing["detected_title"], "")
        self.assertEqual(listing["dirs"], [
            {"name": "contents", "path": str(contents), "has_spice": False,
             "has_game_data": True, "detected_title": "SOUND VOLTEX", "in_library": False},
            {"name": "empty", "path": str(self.game.parent / "empty"), "has_spice": False,
             "has_game_data": False, "detected_title": "", "in_library": False},
            {"name": self.game.name, "path": self.path, "has_spice": True,
             "has_game_data": False, "detected_title": "", "in_library": False},
        ])
        route = "/api/fs/list?" + urlencode({"path": self.path})
        current = self.request(route)
        self.assertEqual(current["dirs"], [])
        self.assertTrue(current["has_spice"])
        self.assertFalse(current["has_game_data"])
        self.request("/api/fs/list?" + urlencode({"path": self.game / "spice64.exe"}), status=400)
        (self.game / "spice64.exe").rename(self.game / "spice.exe")
        (self.game / "popn19.dll").write_bytes(PE86)
        current = self.request(route)
        self.assertTrue(current["has_spice"])
        self.assertTrue(current["has_game_data"])
        self.assertEqual(current["detected_title"], "pop'n music")
        self.assertFalse(config.data_root().exists())

    def test_order_and_sidebar_width_are_remembered(self):
        paths = []
        for name in ("one", "two", "three"):
            (self.root / name).mkdir()
            paths.append(str(self.root / name))
            config.register_game(self.root / name, name)
        library = lambda: [entry.path for entry in config.load_registry()]
        # Unknown paths are ignored, and a game this window doesn't know about yet goes last.
        self.request("/api/games/reorder", {"paths": [paths[2], "/gone", paths[0]]})
        self.assertEqual(library(), [paths[2], paths[0], paths[1]])
        config.register_game(self.root / "one", "renamed")
        self.assertEqual(library(), [paths[2], paths[0], paths[1]])
        self.request("/api/games/reorder", {"paths": "one"}, status=400)

        self.assertEqual(config.sidebar_width(), 0)
        self.request("/api/sidebar", {"width": 321})
        self.assertEqual(config.sidebar_width(), 321)
        for width in (-1, 1.5, True, "300", None, 10 ** 6):
            self.request("/api/sidebar", {"width": width}, status=400)
        self.request("/api/sidebar", {"width": 0})
        self.assertEqual(config.sidebar_width(), 0)
        config.window_file().write_text('{"sidebar_width": "1px; color: red"}')
        self.assertEqual(config.sidebar_width(), 0)

    def test_folder_browser_marks_games_already_in_the_library(self):
        self.post_game("add")
        (self.game.parent / "link").symlink_to(self.game)
        (self.game.parent / "other").mkdir()
        listing = self.request("/api/fs/list?" + urlencode({"path": self.game.parent}))
        self.assertEqual({item["name"]: item["in_library"] for item in listing["dirs"]},
                         {self.game.name: True, "link": True, "other": False})

    def test_folder_browser_reports_bad_paths_and_permissions(self):
        file = self.game / "notes.txt"
        file.touch()
        for path in (self.game / "missing", file):
            error = self.request("/api/fs/list?" + urlencode({"path": path}), status=400)
            self.assertIn("Check the path", error["error"])
        with mock.patch.object(web_gui, "_list_folders", side_effect=PermissionError):
            self.assertIn("permission", self.request("/api/fs/list", status=400)["error"])

    def test_native_picker_cancel_and_fallback(self):
        with mock.patch.object(web_gui.shutil, "which", return_value=None):
            self.assertEqual(self.post_game("pick-folder"), {"unsupported": True})
        with (mock.patch.object(web_gui.shutil, "which", side_effect=lambda name: "/usr/bin/" + name),
              mock.patch.object(sp, "run") as run):
            run.return_value = sp.CompletedProcess([], 0, self.path + "\n")
            self.assertEqual(self.post_game("pick-folder"), {"path": self.path})
            self.assertEqual(run.call_args.args[0], ["/usr/bin/kdialog", "--getexistingdirectory"])
            run.return_value = sp.CompletedProcess([], 1)
            self.assertEqual(self.post_game("pick-folder"), {"path": ""})

    def test_check_uses_cli_saved_flags_and_optional_report(self):
        self.post_game("add")
        self.post_game("config", config={"audio_preset": "safe", "guest": True, "extra_spice_args": "-scard"})
        checks = diagnostics.SetupChecklist("debian")
        checks.add("wine", "Wine runtime", "blocking", "Install Wine.", package="wine")
        with mock.patch.object(cli, "inspect_setup", return_value=("Fix   Install Wine.", False, checks)) as check:
            result = self.post_game("check")
            self.assertEqual(result, {"report": "Fix   Install Wine.", "summary": checks.summary,
                                      "ok": False, "status": "blocking", "items": checks.items})
            args = check.call_args.args
            self.assertEqual(args[:4], (self.game, "spice64.exe", config.runtime_dir(), self.state))
            self.assertIn("scard", args[4].options)
            self.assertTrue(args[-2]["guest"])
            self.assertEqual(args[-1]["pw-quantum"].requested, "128")
            check.return_value = ("Passed", True, diagnostics.SetupChecklist("debian"))
            self.assertTrue(self.post_game("check")["ok"])
        self.assertEqual(list(self.game.iterdir()), [])

    def make_iidx(self):
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>LDJ</model></soft></ea3>")
        (self.game / "bm2dx.dll").touch()
        (self.game / "libaio.dll").touch()

    def test_spicecfg_options_get_the_same_linux_handling_as_flags(self):
        self.make_iidx()
        self.post_game("add")
        self.assertFalse(game.resolve_game(self.game, self.prefix, []).is_tdj)
        self.xml.parent.mkdir(parents=True)
        self.xml.write_text('<games><game name="Beatmania IIDX"><options><option name="iidxtdj" value="/ENABLED"/>'
                            '<option name="scard" value="/ENABLED"/></options></game></games>')
        updated = self.request("/api/games/info?" + urlencode({"path": self.path}))
        self.assertEqual(updated["profile"], "LDJ")
        self.assertEqual(updated["config"]["extra_spice_args"], [])
        info = game.resolve_game(self.game, self.prefix, [])
        self.assertTrue(info.is_tdj)
        self.assertIn("scard", info.options)

    def test_check_iidx_over_http(self):
        self.make_iidx()
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        reader = pcsc.PcscStatus(Path("/run/pcscd/pcscd.comm"), False, [], False)
        with (
            mock.patch.object(web_gui, "diagnostics", diagnostics),
            mock.patch.object(web_gui, "runtime_setup", runtime_setup),
            mock.patch.object(runtime_setup, "select_wine", return_value=("wine", "system PATH")),
            mock.patch.object(cli, "_wine_version", return_value="wine-10.1"),
            mock.patch.object(cli, "_has_lib", return_value=True),
            mock.patch.object(diagnostics, "check_vulkan_driver", return_value="ok"),
            mock.patch.object(cli.audio, "pipewire_available", return_value=True),
            mock.patch.object(diagnostics, "check_gstreamer_h264", return_value=(True, [])) as video,
            mock.patch.object(diagnostics, "check_gstreamer_wma", return_value=(True, [])),
            mock.patch.object(pcsc, "inspect", return_value=reader),
            mock.patch("shutil.which", side_effect=lambda exe: exe if exe in ("wine", "bsdtar") else None),
        ):
            with mock.patch.object(web_gui, "diagnostics", diagnostics):
                result = web_gui._check(self.game, share=True)
            video.assert_called_once_with()
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "blocking")
            self.assertIn(privacy.hide(result["report"]), result["support_report"])
            items = {item["id"]: item for item in result["items"]}
            self.assertNotIn("card_reader", items)
            self.assertNotIn("nvidia_stubs", items)
            self.assertEqual(items["directx"]["action"], "install-directx")
            self.assertEqual(items["dxvk"]["action"], "install-dxvk")
            self.assertNotRegex(result["report"] + result["summary"], r"--\w|-iidxtdj|-scard")
            with (
                mock.patch.object(runtime_setup, "find_dxvk", return_value=(Path("d3d9.dll"), "runtime")),
                mock.patch.object(directx, "available", return_value={lib: Path(lib + ".dll") for lib in directx.LIBS}),
            ):
                ready = self.post_game("check")
            self.assertTrue(ready["ok"])
            self.assertEqual(ready["status"], "ready")
            self.assertFalse(any("action" in item or "command" in item for item in ready["items"]
                                 if item["id"] != "spice_exe"))
            (self.game / "prop/ea3-config.xml").write_text(
                "<ea3><soft><model>LDJ</model></soft>"
                "<network><services>https://example.net/services</services></network></ea3>")
            ignored = "(not used in guest mode)"
            for guest, flags, expected in ((False, "", False), (True, "", True), (True, "-url http://localhost", False)):
                with self.subTest(guest=guest, flags=flags):
                    self.post_game("config", config={"guest": guest, "extra_spice_args": flags})
                    report = self.post_game("check")["report"]
                    self.assertIn("EA3 service URL   configured in prop/", report)
                    self.assertEqual(ignored in report, expected)

    def test_spice2x_requires_registered_game_data(self):
        download = self.mock_spice2x_download()
        route = "/api/actions/install-spice2x"
        data = {"path": self.path}
        dll = self.game / "bm2dx.dll"
        dll.write_bytes(PE64)
        self.assertIn("library", self.request(route, data, status=400)["error"])
        self.post_game("add")
        dll.write_bytes(b"invalid")
        error = self.request(route, data, status=400)
        self.assertIn("no supported game DLL", error["error"])
        download.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [dll])
        self.assertFalse(config.runtime_dir().exists())

    def test_spice2x_rejects_running_game_and_unsafe_destinations_before_download(self):
        download = self.mock_spice2x_download()
        route = "/api/actions/install-spice2x"
        data = {"path": self.path}
        dll = self.game / "popn19.dll"
        dll.write_bytes(PE86)
        self.post_game("add")
        with mock.patch.object(sp, "Popen") as popen:
            popen.return_value.poll.return_value = None
            self.post_game("launch")
            error = self.request(route, data, status=409)
            self.assertEqual(error["error"], "Stop this game before installing spice2x.")
            popen.return_value.poll.return_value = 0
        with (mock.patch.dict(os.environ, {"SPICE2TUX_RUNTIME": str(self.game / "runtime")}),
              mock.patch.object(runtime_setup, "missing_nvidia_dlls", return_value=["nvcuda.dll"])):
            error = self.request(route, data, status=400)
            self.assertIn("outside game folders", error["error"])
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(self.game)
        self.assertIn("outside game folders", self.request(route, data, status=400)["error"])
        download.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [dll])

    def test_spice2x_install_only_locks_its_own_game(self):
        self.stack.enter_context(mock.patch.object(web_gui, "runtime_setup", runtime_setup))
        route = "/api/actions/install-spice2x"
        (self.game / "bm2dx.dll").write_bytes(PE64)
        (self.game / "spice64.exe").write_bytes(PE64)
        self.post_game("add")
        other = Path(self.path).parent / "other game"
        other.mkdir()
        (other / "spice64.exe").write_bytes(PE64)
        self.request("/api/games/add", {"path": str(other)})
        started, finish = threading.Event(), threading.Event()

        def install(*args, **kwargs):
            self.assertEqual(kwargs["channel"], "stable")
            started.set()
            self.assertTrue(finish.wait(10))
            raise RuntimeError("download failed")

        with (mock.patch.object(runtime_setup, "install_spice2x", side_effect=install) as installer,
              mock.patch.object(sp, "Popen") as popen, ThreadPoolExecutor(max_workers=1) as pool):
            popen.return_value.poll.return_value = None
            result = pool.submit(self.request, route, {"path": self.path, "channel": "stable"}, status=500)
            try:
                self.assertTrue(started.wait(10))
                for endpoint in ("launch", "remove"):
                    self.assertIn("still being installed", self.post_game(endpoint, status=409)["error"])
                self.assertIn("still being installed", self.request(route, {"path": self.path}, status=409)["error"])
                popen.assert_not_called()
                self.assertFalse(self.log()["running"])
                self.request("/api/games/launch", {"path": str(other)})
                self.assertEqual(self.request("/api/state")["running"], {str(other): "play"})
            finally:
                finish.set()
            self.assertEqual(result.result()["error"], "download failed")
            installer.assert_called_once()
            # A failed install must not leave the game blocked.
            self.post_game("launch")

    def test_a_removed_game_stays_removed(self):
        self.post_game("add")
        self.post_game("remove")
        self.post_game("config", status=404, config={"fps": True})  # From another window.
        with mock.patch.object(web_gui, "diagnostics") as diagnostics, mock.patch.object(web_gui.lights, "find", return_value=[]):
            diagnostics.apply_lights_fix.return_value = True, "Done"
            with self.assertRaisesRegex(web_gui.RequestError, "library"):
                web_gui.turn_on_lights(self.game, lock=self.server.state.lock)
        self.assertEqual(config.load_registry(), [])

    def test_a_script_that_is_gone_does_not_block_other_changes(self):
        self.post_game("add")
        state = config.game_state_dir(self.game)
        config.save_game_config(state, config.GameConfig(pre_launch="/gone/it's.sh"))
        self.assertTrue(self.post_game("config", config={"fps": True, "pre_launch": "/gone/it's.sh"})["config"]["fps"])
        self.post_game("config", status=400, config={"pre_launch": "~nobody-by-this-name/hook.sh"})

    def test_settings_from_elsewhere_change_the_fingerprint(self):
        self.post_game("add")
        route = "/api/games/fingerprint?" + urlencode({"path": self.path})
        before = self.request(route)
        config.save_game_config(config.game_state_dir(self.game), config.GameConfig(fps=True))
        self.assertNotEqual(self.request(route), before)

    def test_quitting_waits_for_an_install(self):
        started, finish = threading.Event(), threading.Event()

        def install(*args):
            started.set()
            self.assertTrue(finish.wait(10))
            return {"ok": True}

        with mock.patch.object(web_gui, "_action", side_effect=install), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.request, "/api/actions/install-dxvk", {})
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(self.request("/api/shutdown", {}), {"ok": True})
                self.thread.join(timeout=0.4)
                self.assertTrue(self.thread.is_alive())
            finally:
                finish.set()
            self.assertEqual(result.result(), {"ok": True})
            self.thread.join(timeout=3)
            self.assertFalse(self.thread.is_alive())

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_answers_that_come_after_choosing_another_game(self):
        self.run_gui_script("""
            const first = selected, other = {path: "/other", name: "Other", config: {}, model: "KFC"};
            let answer;
            api = () => new Promise(resolve => { answer = resolve; });
            const picking = pickScript($("pre-launch"), "");
            selected = other;
            answer({path: "/a/script.sh"});
            await picking;
            assert.ok(!$("pre-launch").value);
            assert.equal(dirty, false);

            // Installing spice2x for one game leaves the others alone. Shared parts can't.
            fixProgress = "Installing"; fixGame = first; fixing = "install-spice2x";
            assert.equal(fixBusy(), false);
            fixing = "install-dxvk";
            assert.equal(fixBusy(), true);
            selected = first;
            fixing = "install-spice2x";
            assert.equal(fixBusy(), true);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_a_failed_save_can_be_discarded_when_leaving(self):
        self.run_gui_script("""
            let answer = false, asked = 0;
            globalThis.confirm = () => { asked++; return answer; };
            api = async () => { throw new Error("No room"); };
            dirty = true;
            assert.equal(await flushSettings(), false);
            assert.equal(asked, 0);
            assert.equal(await flushSettings({leaving: true}), false);
            assert.equal(dirty, true);
            answer = true;
            assert.equal(await flushSettings({leaving: true}), true);
            assert.equal(dirty, false);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_settings_from_elsewhere_show_up_without_replacing_an_edit(self):
        self.run_gui_script("""
            const shown = [];
            showSettings = game => shown.push(game.config.fps);
            let fps = true;
            api = async () => ({config: {fps}, flags: ""});
            await refreshGame(selected);
            await refreshGame(selected);
            assert.deepEqual(shown, [true]);
            fps = false;
            dirty = true;
            await refreshGame(selected);
            assert.deepEqual(shown, [true]);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_an_unedited_old_command_is_replaced_by_new_settings(self):
        self.run_gui_script("""
            const field = {name: "pre_launch", value: "/it's/hook.sh"};
            invalidCommandField = () => field.value === selected.config.pre_launch ? null : {input: field};
            showSettings = game => { field.value = game.config.pre_launch; };
            selected.config = {pre_launch: field.value};
            api = async () => ({config: {pre_launch: ""}, flags: ""});
            await refreshGame(selected);
            assert.equal(field.value, "");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_add_game_opens_the_picker_after_a_failed_save(self):
        self.run_gui_script("""
            const calls = [];
            api = async url => {
                calls.push(url);
                if (url === "games/config") throw new Error("No room");
                return {path: ""};
            };
            dirty = true;
            await pickFolder();
            assert.deepEqual(calls, ["games/config", "games/pick-folder"]);
            assert.equal(dirty, true);  // Adding a game asks about it.
        """)

    def test_spice2x_version_choice(self):
        release = runtime_setup.Spice2xRelease
        found = [release("prerelease", "26-12-21", "", ""), release("stable", "26-12-07", "", "")]
        self.request("/api/spice2x/versions", status=501)
        self.stack.enter_context(mock.patch.object(web_gui, "runtime_setup", runtime_setup))
        with mock.patch.object(runtime_setup, "spice2x_releases", return_value=found):
            self.assertEqual(self.request("/api/spice2x/versions"), {"minimum": "26-12-21", "versions": [
                {"channel": "prerelease", "tag": "26-12-21", "supports_wine": True},
                {"channel": "stable", "tag": "26-12-07", "supports_wine": False},
            ]})
        with mock.patch.object(runtime_setup, "install_spice2x") as install:
            for channel in ("nightly", ["stable"], 1):
                self.request("/api/actions/install-spice2x", {"path": self.path, "channel": channel}, status=400)
            install.assert_not_called()
            (self.game / "bm2dx.dll").write_bytes(PE64)
            self.post_game("add")
            install.side_effect = RuntimeError("Reached")
            self.request("/api/actions/install-spice2x", {"path": self.path, "channel": "update"}, status=500)
            self.assertEqual(install.call_args.kwargs["channel"], "update")

    def test_install_spice2x_x64_and_shared_stubs_refreshes_game(self):
        self.mock_spice2x_download()
        (self.game / "modules").mkdir()
        dll = self.game / "modules/soundvoltex.dll"
        dll.write_bytes(PE64)
        original = self.post_game("add")
        self.assertTrue(original["has_game_data"])
        self.assertFalse(original["has_spice_exe"])
        self.assertEqual(original["detected_title"], "SOUND VOLTEX")
        self.assertEqual(original["detected_arch"], "x64")
        self.assertEqual(original["detected_spice_exe"], "spice64.exe")
        self.assertEqual(list(self.game.iterdir()), [dll.parent])
        (self.game / "prop").mkdir()
        (self.game / "prop/ea3-config.xml").write_text("<ea3><soft><model>KFC</model><spec>H</spec></soft></ea3>")
        with mock.patch.object(runtime_setup, "missing_nvidia_dlls", return_value=["nvcuda.dll"]):
            result = self.request("/api/actions/install-spice2x", {"path": self.path})
        self.assertTrue(result["ok"])
        self.assertTrue(result["stubs_installed"])
        self.assertEqual(result["message"], "Installed spice2x 26-12-21 and NVIDIA stubs.")
        updated = result["game"]
        self.assertTrue(updated["has_spice_exe"])
        self.assertEqual(updated["config"]["exe"], "")
        self.assertEqual(updated["profile"], "KFC")
        self.assertEqual(self.request("/api/state")["games"], [updated])
        self.assertEqual({p.name for p in self.game.iterdir()}, {"modules", "prop", "spice64.exe", "spicecfg.exe"})
        self.assertEqual(dll.read_bytes(), PE64)
        self.assertEqual((self.game / "spice64.exe").read_bytes(), PE64)
        self.assertEqual((self.game / "spicecfg.exe").read_bytes(), PE86 + b"config")
        for name in runtime_setup.NVIDIA_STUB_DLLS:
            self.assertEqual((config.runtime_dir() / "stubs64" / name).read_bytes(), PE64 + name.encode())

    def test_install_spice2x_x86_is_used_for_checks_and_play(self):
        self.mock_spice2x_download()
        (self.game / "popn19.dll").write_bytes(PE86)
        self.post_game("add")
        original = self.post_game("config", config={"fps": True, "name": "Cabinet"})
        self.assertEqual(original["detected_arch"], "x86")
        self.assertEqual(original["detected_spice_exe"], "spice.exe")
        result = self.request("/api/actions/install-spice2x", {"path": self.path})
        self.assertEqual(result["message"], "Installed spice2x 26-12-21.")
        self.assertFalse(result["stubs_installed"])
        self.assertFalse(config.runtime_dir().exists())
        updated = result["game"]
        self.assertTrue(updated["has_spice_exe"])
        self.assertEqual(updated["config"], original["config"])
        self.assertEqual(json.loads((self.state / "config.json").read_text()), updated["config"])
        self.assertEqual(self.request("/api/state")["games"], [updated])
        checks = diagnostics.SetupChecklist("debian")
        with (
            mock.patch.object(runtime_setup, "select_wine", return_value=("wine", "system PATH")),
            mock.patch.object(cli, "inspect_setup", return_value=("", True, checks)) as check,
            mock.patch.object(cli, "prepare_prefix"),
            mock.patch.object(cli, "emulate_display_modes"),
            mock.patch.object(cli, "replace_japanese_fonts"),
            mock.patch("shutil.which", return_value="/usr/bin/wine"),
            mock.patch.object(sp, "Popen") as popen,
        ):
            self.post_game("check")
            self.assertEqual(check.call_args.args[1], "spice.exe")
            popen.return_value.wait.return_value = 0
            self.assertEqual(cli.run({"game": self.path}, []), 0)
            self.assertEqual(popen.call_args.args[0][:2], ["/usr/bin/wine", "spice.exe"])
        self.assertEqual({p.name: p.read_bytes() for p in self.game.iterdir()}, {
            "popn19.dll": PE86, "spice.exe": PE86, "spicecfg.exe": PE86 + b"config",
        })

    def test_x86_game_uses_spice_exe_added_by_hand(self):
        (self.game / "popn19.dll").write_bytes(PE86)
        (self.game / "spice64.exe").write_bytes(PE64)  # The archive has both.
        self.assertFalse(self.post_game("add")["has_spice_exe"])
        (self.game / "spice.exe").write_bytes(PE86)
        self.assertTrue(self.post_game("add")["has_spice_exe"])
        self.assertEqual(game.default_exe(self.game), "spice.exe")
        self.assertEqual(game.default_exe(self.root), "spice64.exe")

    def test_install_spice2x_x86_preserves_explicit_launcher_override(self):
        self.mock_spice2x_download()
        (self.game / "popn19.dll").write_bytes(PE86)
        config.save_game_config(self.state, config.GameConfig(exe="custom.exe"))
        self.post_game("add")
        updated = self.request("/api/actions/install-spice2x", {"path": self.path})["game"]
        self.assertFalse(updated["has_spice_exe"])
        self.assertEqual(updated["config"]["exe"], "custom.exe")
        self.assertEqual(config.load_game_config(self.state).exe, "custom.exe")

    def test_install_stubs_only_writes_outside_registered_games(self):
        download = self.mock_spice2x_download()
        route = "/api/actions/install-nvidia-stubs"
        self.post_game("add")
        with mock.patch.dict(os.environ, {"SPICE2TUX_RUNTIME": self.path}):
            self.assertIn("outside game folders", self.request(route, {}, status=400)["error"])
        download.assert_not_called()
        result = self.request(route, {"path": self.path})
        self.assertEqual(result, {"ok": True, "message": "NVIDIA stubs installed (spice2x 26-12-21)."})
        stubs = config.runtime_dir() / "stubs64"
        self.assertEqual({p.name: p.read_bytes() for p in stubs.iterdir()},
                         {name: PE64 + name.encode() for name in runtime_setup.NVIDIA_STUB_DLLS})
        self.assertEqual(list(self.game.iterdir()), [])

    def test_log_includes_failure_saved_just_before_exit(self):
        state = web_gui.LauncherState()
        log = self.state / "logs/launcher.log"
        log.parent.mkdir(parents=True)

        def finish():
            log.write_text("final error")
            web_gui.logs.keep_failed(log)
            return 5

        state.processes[self.game] = mock.Mock(poll=finish)
        result = state.log(self.game)
        self.assertFalse(result["running"])
        self.assertEqual(result["exit_code"], 5)
        self.assertEqual(result["log"], "final error")
        self.assertTrue(result["logs"][0]["failed"])

    @unittest.skipUnless(NODE, "Node.js is needed to check log selection")
    def test_missing_selected_log_reloads_latest(self):
        self.run_gui_script("""
            const old = "launcher.1.log";
            logChoice = old;
            $("log").textContent = "previous";
            const logs = [{name: "launcher.log", ended: 1}];
            const requests = [];
            api = async url => {
                requests.push(url);
                assert.equal($("log").textContent, "previous");
                return {running: false, logs, log: requests.length === 1 ? "" : "latest"};
            };
            await readLog(selected.path);
            const url = "games/log?path=" + encodeURIComponent(selected.path);
            assert.deepEqual(requests, [url + "&log=" + old, url]);
            assert.equal(logChoice, "");
            assert.equal($("log").textContent, "latest");
            assert.equal($("copy").disabled, false);
        """)

    def test_log_returns_last_hundred_lines(self):
        self.assertEqual(self.log(), {"log": "", "running": False, "exit_code": None, "logs": []})
        log = self.state / "logs/launcher.log"
        log.parent.mkdir(parents=True)
        lines = [str(i) + " <script> " + "x" * 150 for i in range(250)]
        log.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.log()["log"].splitlines(), lines[-100:])

    def test_log_shows_the_newest_session_or_a_chosen_one(self):
        folder = self.state / "logs"
        folder.mkdir(parents=True)
        for ended, name in enumerate(("launcher.1.log", "launcher.log", "configure.log"), 1):
            (folder / name).write_text(name)
            os.utime(folder / name, (ended, ended))
        (folder / "secret.log").write_text("secret")
        result = self.log()
        self.assertEqual(result["log"], "configure.log")
        self.assertEqual([(log["name"], log["mode"]) for log in result["logs"]],
                         [("configure.log", "cfg"), ("launcher.log", "play"), ("launcher.1.log", "play")])
        for name, text in (("launcher.1.log", "launcher.1.log"), ("secret.log", ""), ("../config.json", "")):
            query = urlencode({"path": self.path, "log": name})
            self.assertEqual(self.request("/api/games/log?" + query)["log"], text)

    @unittest.skipUnless(NODE, "Node.js is needed to check sharing diagnostics")
    def test_diagnostics_are_shown_before_saving(self):
        self.run_gui_script("""
            const share = $("share");
            const lines = () => $("share-text").children.map(row => row.textContent.trim()).join("|");
            let logs = "Log", opened = false;
            const saved = [];
            api = async (url, data) => {
                if (url === "games/diagnostics") return {id: "a1", setup: "Setup", logs};
                assert.equal(url, "games/save-diagnostics");
                saved.push(data);
                if (saved.length === 1) throw new Error("Out of date");
                return {ok: opened, message: "It is in /folder"};
            };
            await $("diagnostics").onclick();
            assert.ok(share.open);
            assert.equal(lines(), "Setup||Log");
            await $("share-save").onclick();
            assert.equal($("share-error").textContent, "Out of date");
            await $("share-save").onclick();
            assert.ok(share.open);  // Without a file manager, it says where the file is.
            assert.equal($("share-error").textContent, "It is in /folder");

            $("share-logs").checked = false;
            $("share-logs").onchange();
            assert.equal(lines(), "Setup");
            assert.equal($("share-error").textContent, "");
            opened = true;
            await $("share-save").onclick();
            assert.ok(!share.open);
            assert.deepEqual(saved.map(({id, logs}) => [id, logs]), [["a1", true], ["a1", true], ["a1", false]]);

            logs = "";
            await $("diagnostics").onclick();
            assert.ok($("share-logs-row").hidden);
            assert.equal($("share-error").textContent, "");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to check copying a setup")
    def test_a_new_game_offers_the_setup_of_another_version(self):
        self.run_gui_script("""
            const dialog = $("copy-dialog");
            const messages = [];
            toast = (...args) => messages.push(args);
            showSettings = () => {};
            const settled = () => { reports.set(selected.path, ready); updateStatus(); };
            refreshHealth = settled;
            const game = Object.assign(selected, {name: "New", series: "LDJ", date_code: "", has_setup: false});
            const version = (path, extra) => ({...game, path, name: path, has_setup: true, ...extra});
            games = [game, version("/kfc", {series: "KFC"}), version("/empty", {has_setup: false}), version("/a", {date_code: "2015000000"})];
            playable();
            const shown = () => visible("setup-offer", "copy-setup");
            assert.equal(shown(), "setup-offer");
            assert.equal($("setup-offer-title").textContent, "Import your setup from /a?");
            assert.ok($("offer-from").hidden);
            running.add(game.path);  // It can't be replaced while the game runs.
            updateStatus();
            assert.equal(shown(), "copy-setup");
            assert.ok($("copy-setup").disabled);
            running.clear();
            crashes.add(game.path);  // One message at a time.
            updateStatus();
            assert.equal(shown(), "copy-setup");
            crashes.clear();
            updateStatus();

            games.push(version("/b", {date_code: "2016000000"}));
            await openCopy();
            assert.deepEqual($("copy-from").options.map(option => option.value), ["/b", "/a"]);
            assert.ok($("copy-account").checked);
            $("copy-account").checked = false;
            $("copy-from").selectedIndex = 1;
            let sent;
            api = async (url, data) => { sent = [url, data]; throw new Error("Busy"); };
            await $("copy-confirm").onclick();
            assert.ok(dialog.open);
            assert.equal($("copy-error").textContent, "Busy");
            assert.deepEqual(sent, ["games/copy-setup", {path: game.path, from: "/a", account: false}]);
            api = async (url, data) => { sent = [url, data]; return {game: {has_setup: true}, message: "", undo: "5"}; };
            await $("copy-confirm").onclick();
            assert.ok(!dialog.open);
            assert.equal(messages.at(-1)[0], "Setup imported from /a.");
            assert.equal(shown(), "copy-setup");
            api = async (url, data) => { sent = [url, data]; return {game: {has_setup: false}}; };
            await messages.at(-1)[1]();
            assert.deepEqual(sent, ["games/restore-setup", {path: game.path, backup: "5", cards: false}]);

            // The offer brings the same things, and can be hidden for good.
            assert.equal(shown(), "setup-offer");
            assert.equal($("setup-offer-title").textContent, "Import your setup from another version?");
            $("offer-from").value = "/b";
            $("offer-account").checked = true;
            api = async (url, data) => { sent = [url, data]; return {game: {}, message: "Kept your server.", undo: "6"}; };
            await $("setup-offer-copy").onclick();
            assert.deepEqual(sent, ["games/copy-setup", {path: game.path, from: "/b", account: true}]);
            assert.equal($("message").textContent, "Kept your server.");
            selected = games[1];  // Someone opened another game while it was importing.
            $("notice").onclose();
            assert.deepEqual(messages.at(-1), ["Setup of New imported from /b."]);
            selected = game;
            const before = messages.length;
            $("notice").close();
            assert.equal(messages.length, before + 1);  // Undo comes after the message.
            api = async (url, data) => { sent = [url, data]; return {hidden_hints: ["import"]}; };
            await $("offer-dismiss").onclick();
            assert.deepEqual(sent, ["games/hide-hint", {path: game.path, hint: "import"}]);
            assert.equal(shown(), "copy-setup");
        """)

    def test_newer_release(self):
        with mock.patch.object(web_gui.updates, "newer_release", return_value="") as newer:
            self.assertEqual(self.request("/api/release"), {"version": ""})
            self.request("/api/release/notes", {}, status=400)
            newer.return_value = "2026.12.27.1"
            self.assertEqual(self.request("/api/release")["version"], "2026.12.27.1")
            newer.side_effect = AssertionError  # The click doesn't check again.
            with mock.patch.object(web_gui, "_xdg_open", return_value=True) as opened:
                self.assertTrue(self.request("/api/release/notes", {})["ok"])
            opened.assert_called_once_with("https://github.com/OffbeatDX/spice2tux/releases/tag/v2026.12.27.1")
            with mock.patch.object(web_gui, "_xdg_open", return_value=False):
                self.assertIn("releases/tag/v2026.12.27.1", self.request("/api/release/notes", {})["message"])

    def test_spice2x_release_check(self):
        for changed in (True, False):
            with mock.patch.object(web_gui.updates, "check_components", return_value=changed):
                self.assertEqual(self.request("/api/components/release"), {"changed": changed})

    @unittest.skipUnless(NODE, "Node.js is needed to check DXVK updates")
    def test_switching_dxvk_rechecks_every_game(self):
        self.run_gui_script("""
            const item = {id: "dxvk", label: "DXVK", status: "ok", detail: "", action: "switch-dxvk", action_label: "Go Back to 3.1"};
            capabilities = {can_install_dxvk: true};
            assert.ok(canFix(item));
            refreshHealth = () => {};
            flushSettings = async () => true;
            const sent = [];
            api = async url => { sent.push(url); return {ok: true, message: "Done"}; };
            for (const path of [selected.path, "/other"]) reports.set(path, {result: {status: "ready", items: [item]}});
            await runFixes(["switch-dxvk"]);
            assert.deepEqual(sent, ["actions/switch-dxvk"]);
            assert.ok(reports.get(selected.path).stale && reports.get("/other").stale);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to check spice2x updates")
    def test_spice2x_update_takes_one_click(self):
        self.run_gui_script("""
            const update = {id: "spice_exe", label: "spice2x", status: "recommended", detail: "", update: "prerelease",
                            action: "install-spice2x", action_label: "Update spice2x"};
            selected.has_spice_exe = true;
            let checks = 0, asked = 0;
            refreshHealth = () => { checks++; };
            const fresh = () => reports.set(selected.path, {result: {status: "recommended", items: [update]}});
            fresh();
            for (const answer of [{changed: false}, null]) {
                api = async () => { if (!answer) throw new Error("offline"); return answer; };
                await checkComponents();
                assert.equal(checks, 0);
                assert.ok(!reports.get(selected.path).stale);
            }
            api = async () => ({changed: true});
            await checkComponents();
            assert.equal(checks, 1);
            assert.ok(reports.get(selected.path).stale);

            const sent = [];
            api = async (url, data) => { sent.push([url, data.channel]); return {ok: true, message: "Done"}; };
            flushSettings = async () => true;
            chooseVersion = async () => { asked++; return "stable"; };
            fresh();
            await runFixes(["install-spice2x"]);
            assert.deepEqual(sent.pop(), ["actions/install-spice2x", "update"]);
            assert.equal(asked, 0);
            reports.set(selected.path, {result: {status: "ready", items: [{...update, status: "ok", update: undefined}]}});
            await runFixes(["install-spice2x"]);
            assert.deepEqual(sent.pop(), ["actions/install-spice2x", "stable"]);
            assert.equal(asked, 1);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to check the release icon")
    def test_icon_for_a_newer_release(self):
        self.run_gui_script("""
            $("release").hidden = true;
            api = async () => { throw new Error("offline"); };
            await checkRelease();
            api = async () => ({});
            await checkRelease();
            assert.ok($("release").hidden);
            api = async () => ({version: "2026.12.27.1"});
            await checkRelease();
            assert.ok(!$("release").hidden);
            assert.equal($("release-title").textContent, "Spice2Tux 2026.12.27.1 is out");
            assert.match($("release").getAttribute("aria-label"), /^Spice2Tux 2026.12.27.1 is out/);
            const sent = [];
            api = async (...args) => { sent.push(args); return {ok: true}; };
            await $("release").onclick();
            assert.deepEqual(sent, [["release/notes", {}]]);
            assert.ok(!$("notice").open);
            api = async () => ({ok: false, message: "They’re at example.test"});
            await $("release").onclick();
            assert.equal($("message").textContent, "They’re at example.test");
            $("notice-title").textContent = "";
            api = async () => { throw new Error("Gone"); };
            await $("release").onclick();
            assert.equal($("notice-title").textContent, "Couldn’t open the release notes");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to check the lights message")
    def test_lights_that_are_off_are_offered_next_to_play(self):
        self.run_gui_script("""
            const lights = {id: "controller_lights", label: "Controller lights", status: "recommended", action: "fix-lights",
                            action_label: "Fix Lights", detail: "Your A has lights.",
                            admin: {summary: "", steps: [], commands: ["one"], manual: "", undo: ""}};
            const show = (...items) => {
                reports.set(selected.path, {result: {status: "recommended", items}});
                updateStatus();
                return visible("setup-offer", "lights-offer", "audio-advice");
            };
            playable();
            capabilities.can_fix_lights = true;
            Object.assign(selected, {has_spice_exe: true, audio_advice: {kind: "try", preset: "steady", sessions: 2, frames: 64, now: 32}});
            assert.equal(show({...lights, status: "ok", action: undefined}), "audio-advice");
            assert.equal(show(lights), "lights-offer");  // One message at a time.
            assert.equal($("lights-text").textContent, "Your A has lights.");
            show(lights, {...lights, detail: "Your B has lights."});
            assert.equal($("lights-text").textContent, "Your A has lights. Your B has lights.");
            assert.equal(show(lights, {id: "wine", label: "Wine", status: "blocking"}), "");
            assert.equal($("lights-text").textContent, "");  // So it's announced once it's shown.
            Object.assign(selected, {series: "A", has_setup: false});
            games = [selected, {...selected, path: "/b", name: "B", date_code: "", has_setup: true}];
            assert.equal(show(lights), "setup-offer");
            games = [selected];
            crashes.add(selected.path);
            assert.equal(show(lights), "");
            crashes.clear();
            running.add(selected.path);
            assert.equal(show(lights), "");
            running.clear();
            show(lights);

            const sent = [];
            refreshHealth = () => {};
            toast = () => {};
            api = async (...args) => { sent.push(args); return {ok: true, message: "Ready"}; };
            const cancelled = $("lights-fix").onclick();
            $("admin-cancel").onclick();
            await cancelled;
            assert.deepEqual(sent, []);
            assert.ok(!$("play").disabled && !$("lights-fix").disabled);
            const turningOn = $("lights-fix").onclick();
            assert.ok($("admin").open);  // Nothing runs as root before it's shown.
            assert.ok($("play").disabled);
            assert.deepEqual(sent, []);
            $("admin-continue").onclick();
            await turningOn;
            assert.equal(sent[0][0], "actions/fix-lights");
            assert.deepEqual(sent[0][1].approved, ["one"]);

            show(lights);
            sent.length = 0;
            api = async (...args) => { sent.push(args); return {hidden_hints: ["lights"]}; };
            await $("lights-dismiss").onclick();
            assert.deepEqual(sent, [["games/hide-hint", {path: selected.path, hint: "lights"}]]);
            assert.equal(show(lights), "audio-advice");
            assert.equal($("details-count").textContent, "1 recommended");  // It's still in the checklist.
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to check restoring a setup")
    def test_restoring_a_setup_can_be_undone_from_the_message(self):
        self.run_gui_script("""
            const dialog = $("restore-dialog");
            showSettings = refreshHealth = () => {};
            let message, undo;
            toast = (...args) => [message, undo] = args;
            const now = Date.now() / 1000;
            const backups = [{id: "3", time: now, label: "Before opening spicecfg", changes: [], cards: ""},
                             {id: "2", time: now, label: "Before copying from A", reason: "copy", source: "A", changes: ["patches"], cards: "replace"},
                             {id: "1", time: 0, label: "Before opening spicecfg", changes: [], cards: "remove"}];
            const sent = [];
            api = async (url, data) => {
                if (url === "games/backups") return {backups};
                sent.push([data.backup, data.cards]);
                return {game: {...selected}, message: "Kept.", undo: "4"};
            };
            await openRestore();
            let rows = $("backup-list").children;
            const inputs = rows.map(row => row.children[0]);
            assert.equal(rows[1].children[1].children[1].textContent, "Before importing from A");
            assert.deepEqual(inputs.map(input => [input.disabled, input.checked]), [[true, false], [false, true], [false, false]]);
            assert.match(rows[1].children[1].children[0].textContent, /^Today, /);
            assert.ok(!$("restore-cards-row").hidden);
            assert.ok(!$("restore-cards").checked);
            $("restore-cards").checked = true;
            await $("restore-confirm").onclick();
            assert.ok(!dialog.open);
            assert.equal(message, "Setup restored. Kept.");
            await undo();
            assert.deepEqual(sent, [["2", true], ["4", true]]);

            await openRestore();
            rows = $("backup-list").children;
            rows[2].children[0].onchange();
            assert.match($("restore-cards-text").textContent, /^Also remove/);
            assert.ok(!$("restore-confirm").disabled);
            $("restore-cards").checked = false;  // Then there's nothing left to restore.
            $("restore-cards").onchange();
            assert.ok($("restore-confirm").disabled);
            $("restore-cards").checked = true;
            $("restore-cards").onchange();
            api = async () => { throw new Error("Busy"); };
            await $("restore-confirm").onclick();
            assert.ok(dialog.open);
            assert.equal($("restore-error").textContent, "Busy");
        """)

    def test_restoring_a_setup_over_http(self):
        self.make_iidx()
        self.assertFalse(self.post_game("add")["has_backups"])
        self.post_game("config", config={"fps": True})
        folder = Path(self.path)
        web_gui.setups.back_up(folder, config.game_state_dir(folder), "spicecfg")
        self.post_game("config", config={"fps": False})
        backup, = self.request("/api/games/backups", {"path": self.path})["backups"]
        self.assertEqual(backup["changes"], ["launch settings"])
        result = self.request("/api/games/restore-setup", {"path": self.path, "backup": backup["id"]})
        self.assertTrue(result["game"]["config"]["fps"])
        self.request("/api/games/restore-setup", {"path": self.path, "backup": result["undo"]})
        self.request("/api/games/restore-setup", {"path": self.path, "backup": "nope"}, status=400)
        self.request("/api/games/backups", {"path": str(self.root)}, status=404)

    def test_copying_a_setup_over_http(self):
        self.make_iidx()
        self.post_game("add")
        other = self.root / "Games/other"
        shutil.copytree(self.game, other)
        self.request("/api/games/add", {"path": str(other)})
        self.post_game("config", config={"fps": True})
        result = self.request("/api/games/copy-setup", {"path": str(other), "from": self.path})
        self.assertTrue(result["game"]["config"]["fps"])
        self.assertTrue(result["game"]["has_setup"])
        self.request("/api/games/restore-setup", {"path": str(other), "backup": result["undo"]})
        self.assertFalse(self.request("/api/state")["games"][1]["has_setup"])
        self.request("/api/games/copy-setup", {"path": str(other), "from": str(self.root)}, status=404)

    @mock.patch.object(web_gui, "diagnostics", diagnostics)
    def test_diagnostics_are_saved_as_shown(self):
        self.post_game("diagnostics", status=400)  # Only for games in the library.
        self.post_game("add")
        self.post_game("save-diagnostics", status=400)  # Nothing was shown yet.
        log = self.state / "logs/launcher.log"
        log.parent.mkdir(parents=True)
        log.write_text("Launching: wine spice64.exe -w -url http://play.example.test\n" + "line\n" * 5000)
        with (mock.patch.object(cli, "inspect_setup", return_value=("Passed", True, diagnostics.SetupChecklist("debian"))),
              mock.patch.object(web_gui, "_open_folder", return_value={"ok": True, "message": ""}) as show):
            shown = self.post_game("diagnostics")
            self.assertIn("Launching: wine spice64.exe -w -url [hidden]", shown["logs"])
            log.write_text("A new launch\n")
            for with_logs, text in ((True, f"{shown['setup']}\n\n{shown['logs']}\n"), (False, shown["setup"] + "\n")):
                self.post_game("save-diagnostics", logs=with_logs, id=shown["id"])
                folder = show.call_args.args[0]
                self.assertEqual([path.read_text() for path in folder.iterdir()], [text])
            self.assertEqual(folder, self.state / "diagnostics")
            self.post_game("diagnostics")  # Another window has a newer report.
            self.post_game("save-diagnostics", id=shown["id"], status=400)
            shown = self.post_game("diagnostics")
            self.post_game("remove")
            self.post_game("add")
            self.post_game("save-diagnostics", id=shown["id"], status=400)

    def test_copied_log_hides_private_details(self):
        folder = self.state / "logs"
        folder.mkdir(parents=True)
        start = "services : http://play.example.test/core\n" + "line\n" * 150
        (folder / "launcher.log").write_text(start + "connect(play.example.test:80)\n")
        (folder / "launcher.1.log").write_text("card E004010012345678\n")
        os.utime(folder / "launcher.1.log", (1, 1))
        copy = lambda **query: self.request("/api/games/log-to-copy?" + urlencode({"path": self.path, **query}))["log"]
        self.assertEqual(copy().splitlines(), ["line"] * 99 + ["connect([hidden]:80)"])
        self.assertEqual(copy(log="launcher.1.log").strip(), "card [hidden]")
        self.assertEqual(copy(log="missing.log"), "")
        # The log only has the server's name, because spice2x masks the option.
        self.post_game("add")
        self.post_game("config", config={"extra_spice_args": "-url other.example.test:8083"})
        advice = "  dxvk detected\n      advice\n      more\n"
        (folder / "launcher.log").write_text("line\n" * 50 + advice + "line\n" * 97 + "timeout: other.example.test\n")
        self.assertEqual(copy().splitlines(), ["line"] * 99 + ["timeout: [hidden]"])
        self.assertIn("other.example.test", self.log()["log"])

    def test_locate_moves_a_game_that_went_missing(self):
        self.make_iidx()
        (self.game / "bm2dx.dll").write_bytes(PE64)
        self.post_game("add")
        self.post_game("config", config={"fps": True})
        self.assertFalse(self.request("/api/state")["games"][0]["folder_missing"])
        new = self.root / "Games/moved"
        self.post_game("locate", folder=str(new), status=400)
        self.game.rename(new)
        self.assertTrue(self.request("/api/state")["games"][0]["folder_missing"])
        self.assertTrue(self.request("/api/games/fingerprint?" + urlencode({"path": self.path}))["folder_missing"])
        self.assertIn("no game", self.post_game("locate", folder=str(self.root), status=400)["error"])
        with mock.patch.object(web_gui, "shortcuts", shortcuts), \
                mock.patch.object(shortcuts, "move_steam_shortcuts", side_effect=RuntimeError("open")):
            result = self.post_game("locate", folder=str(new / "modules/.."))
        self.assertIn("Exit Steam", result["message"])
        self.assertEqual(result["game"]["path"], str(new))
        self.assertTrue(result["game"]["config"]["fps"])
        self.assertFalse(result["game"]["folder_missing"])
        self.post_game("locate", folder=str(new), status=404)

    def test_locate_checks_the_game_and_ignores_links_in_its_old_place(self):
        self.make_iidx()
        (self.game / "bm2dx.dll").write_bytes(PE64)
        self.post_game("add")
        shared = self.root / "shared.xml"
        shared.write_text("<ea3><soft><model>LDJ</model></soft></ea3>")
        self.post_game("config", config={"fps": True, "extra_spice_args": f"-e {shared}"})
        new, other = self.root / "Games/moved", self.root / "Games/other"
        self.game.rename(new)
        (other / "modules").mkdir(parents=True)
        (other / "modules/soundvoltex.dll").write_bytes(PE64)
        self.assertIn("SOUND VOLTEX", self.post_game("locate", folder=str(other), status=400)["error"])
        for target in (self.root / "unplugged", new):
            with self.subTest(target=target):
                self.game.unlink(missing_ok=True)
                self.game.symlink_to(target)
                shown, = self.request("/api/state")["games"]
                self.assertTrue(shown["folder_missing"])
                self.assertTrue(shown["config"]["fps"])
        result = self.post_game("locate", folder=str(new))
        self.assertTrue(result["game"]["config"]["fps"])
        self.assertEqual(result["game"]["path"], str(new))

    def test_locate_recognizes_the_same_game(self):
        def folder(name, dll, model="", extra=()):
            path = self.root / "Games" / name
            (path / "modules").mkdir(parents=True)
            (path / "modules" / dll).write_bytes(PE64)
            for file, code in {"ea3-config.xml": model, **dict(extra)}.items():
                if code:
                    (path / "prop").mkdir(exist_ok=True)
                    (path / "prop" / file).write_text(f"<ea3><soft><model>{code}</model></soft></ea3>")
            return path

        shared = self.root / "shared.xml"
        outside, inside = f"-e {shared}", "-e prop/own.xml"
        ddr, popn, iidx = "arkmdxp3.dll", "popn22.dll", "bm2dx.dll"
        cases = [
            ("M39", popn, "", outside, (popn, "M39"), True),
            ("MDX", ddr, "", outside, (ddr, ""), True),
            ("MDX", ddr, "", outside, ("jubeat.dll", "L44"), False),
            ("MDX", ddr, "MDX", "", ("jubeat.dll", ""), False),
            ("MDX", ddr, "", outside, (iidx, ""), False),
            ("K39", "popn19.dll", "", outside, ("popn19.dll", ""), True),
            ("L39", "popn20.dll", "L39", "", ("popn20.dll", "L39"), True),
            ("JDJ", iidx, "JDJ", "", (iidx, "JDJ"), True),
            ("KDZ", iidx, "", outside, (iidx, "LDJ"), False),
            ("KDZ", iidx, "", outside, (iidx, "KDZ"), True),
            ("LDJ", iidx, "JDZ", inside, (iidx, "JDZ", [("own.xml", "LDJ")]), True),
        ]
        for i, (model, dll, own, flags, target, found) in enumerate(cases):
            with self.subTest(model=model, target=target):
                shared.write_text(f"<ea3><soft><model>{model}</model></soft></ea3>")
                old = folder(f"old{i}", dll, own, [("own.xml", model)] if flags == inside else ())
                self.path = str(old)
                self.post_game("add")
                self.post_game("config", config={"extra_spice_args": flags})
                if model in ("K39", "L39", "JDJ"):
                    self.post_game("config", config={"name": "My cab"})
                self.assertEqual(config.find_registered_game(str(old)).model, model)
                shutil.rmtree(old)
                self.post_game("locate", folder=str(folder(f"new{i}", *target)), status=200 if found else 400)

    def test_locate_accepts_the_old_place_when_it_links_to_the_new_one(self):
        self.make_iidx()
        (self.game / "bm2dx.dll").write_bytes(PE64)
        self.post_game("add")
        new = self.root / "Games/moved"
        self.game.rename(new)
        self.game.symlink_to(new)
        result = self.post_game("locate", folder=self.path)
        self.assertEqual(result["game"]["path"], str(new))

    def test_locate_updates_shortcuts_from_every_earlier_move(self):
        self.make_iidx()
        (self.game / "bm2dx.dll").write_bytes(PE64)
        self.post_game("add")
        first, second = self.root / "Games/first", self.root / "Games/second"
        with (mock.patch.object(web_gui, "shortcuts", shortcuts),
              mock.patch.object(shortcuts, "move_desktop_shortcuts", side_effect=OSError("read-only")),
              mock.patch.object(shortcuts, "move_steam_shortcuts", return_value=0) as steam):
            self.game.rename(first)
            self.assertIn("read-only", self.post_game("locate", folder=str(first))["message"])
            first.rename(second)
            self.path = str(first)
            self.post_game("locate", folder=str(second))
        self.assertEqual([call.args[0] for call in steam.call_args_list], [self.game, first, self.game])

    @unittest.skipUnless(NODE, "Node.js is needed to check missing folders")
    def test_missing_folder_offers_to_locate_it(self):
        self.run_gui_script("""
            toast = () => {};
            updateStatus = realUpdateStatus;
            const old = selected;
            const requests = [];
            const moved = {...old, path: "/new"};
            api = async (url, data) => {
                requests.push([url, data]);
                if (url.startsWith("games/fingerprint")) return {fingerprint: "a", folder_missing: true};
                if (url.startsWith("games/log")) return {running: false, logs: [], log: ""};
                if (url === "games/pick-folder") return {path: "/new"};
                if (url === "games/locate") return {game: moved, message: ""};
                throw new Error("Unexpected " + url);
            };
            await syncSetup();
            await tick();
            assert.equal(visible("locate", "install-all", "play", "cfg", "stop"), "locate");
            // Settings can't be saved without the folder, but the logs are still there.
            assert.equal(visible("settings-tab", "settings-panel", "logs-tab", "logs-panel"), "logs-tab logs-panel");
            assert.match($("log").textContent, /after you play/);
            assert.match($("status-text").textContent, /folder/);
            assert.deepEqual(requests.map(([url]) => url.split("?")[0]), ["games/fingerprint", "games/log"]);  // Nothing to check.

            // Unsaved changes can't be saved now, and mustn't block leaving.
            dirty = true;
            assert.ok(await flushSettings({leaving: true}));
            assert.ok(!dirty);

            let shown;
            selectGame = game => shown = game;
            await $("locate").onclick();
            assert.deepEqual(requests.at(-1), ["games/locate", {path: old.path, folder: "/new"}]);
            assert.equal(shown, moved);
            assert.ok(games.includes(moved) && !games.includes(old));

            // Someone can look at another game while the desktop's folder dialog is open.
            games = [old, selected = {...old, path: "/other"}];
            shown = null;
            await locateGame(old, "/new");
            assert.equal(shown, null);
            assert.deepEqual(games.map(game => game.path), ["/new", "/other"]);

            // Closing the desktop's dialog doesn't change what an open Add Game picker is for.
            api = async () => ({path: ""});
            await pickFolder(old);
            assert.equal(locating, null);
            // Another window removed the game in the meantime.
            api = async () => ({game: moved, message: ""});
            games = [selected];
            await locateGame(old, "/new");
            assert.deepEqual(games.map(game => game.path), ["/other", "/new"]);

            // A drive that comes back needs a new check.
            selected.folder_missing = true;
            selected.config = {};
            reports.set("/other", {result: {status: "ready"}});
            let checkedAgain = false;
            updateStatus = () => checkedAgain = !selected.folder_missing;
            api = async () => ({...selected, folder_missing: false, config: {}});
            await refreshGame(selected);
            assert.ok(!reports.has("/other"));
            assert.ok(checkedAgain);
        """)

    def test_game_folder_opens(self):
        route = "/api/actions/open-game-folder"
        self.request(route, {"path": self.path}, status=400)  # Only for games in the library.
        self.post_game("add")
        with (mock.patch.object(web_gui.shutil, "which", return_value="/usr/bin/xdg-open") as which,
              mock.patch.object(sp, "Popen") as popen):
            popen.return_value.wait.return_value = 0
            self.assertTrue(self.request(route, {"path": self.path})["ok"])
            self.assertEqual(popen.call_args.args[0], ["/usr/bin/xdg-open", self.path])
            which.return_value = None
            self.assertIn(self.path, self.request(route, {"path": self.path})["message"])
            self.game.rmdir()
            self.request(route, {"path": self.path}, status=400)

    def test_closed_hints_stay_closed_without_becoming_part_of_the_setup(self):
        self.post_game("hide-hint", hint="configure", status=400)  # Only for games in the library.
        self.assertFalse(self.post_game("add")["has_setup"])
        self.post_game("hide-hint", hint="anything", status=400)
        self.assertEqual(self.post_game("hide-hint", hint="configure"), {"hidden_hints": ["configure"]})
        self.post_game("hide-hint", hint="import")
        self.post_game("hide-hint", hint="lights")
        shown = self.request("/api/state")["games"][0]
        self.assertEqual(shown["hidden_hints"], ["configure", "import", "lights"])
        self.assertFalse(shown["has_setup"])
        web_gui.setups.back_up(self.game, self.state, "spicecfg")
        backup, = web_gui.setups.backups(self.state)
        self.assertFalse(any("hints" in name for name in backup.files))
        (self.state / "hints.json").write_text('{"hidden": 3}')
        self.assertEqual(config.hidden_hints(self.state), [])

    def test_opens_on_the_game_played_last(self):
        others = [self.root / "Games" / name for name in ("a", "b", "gone")]
        for ended, folder in enumerate(others, 1):
            folder.mkdir()
            self.request("/api/games/add", {"path": str(folder)})
            self.assertEqual(self.request("/api/state")["selected"], "")
        for ended, (folder, name) in enumerate(((others[0], "launcher.log"), (others[1], "launcher.log"),
                                                (others[0], "configure.log"), (others[2], "launcher.log")), 1):
            log = config.game_state_dir(folder) / "logs" / name
            log.parent.mkdir(parents=True, exist_ok=True)
            log.touch()
            os.utime(log, (ended, ended))
        others[2].rmdir()  # On a drive that isn't connected.
        self.assertEqual(self.request("/api/state")["selected"], str(others[1]))

    def test_only_this_launchers_last_session_has_an_exit_code(self):
        state = self.server.state
        folder = self.state / "logs"
        folder.mkdir(parents=True)
        for ended, name in ((5, "launcher.1.log"), (20, "launcher.log"), (30, "configure.log")):
            (folder / name).write_text(name)
            os.utime(folder / name, (ended, ended))
        state.processes[self.game], state.launched[self.game] = mock.Mock(poll=lambda: None), (10, "play")
        logs = lambda: [{key: log.get(key) for key in ("name", "live", "exit_code")} for log in self.log()["logs"]]
        row = lambda name, live=None, code=None: {"name": name, "live": live, "exit_code": code}
        self.assertEqual(logs(), [row("configure.log"), row("launcher.log", True), row("launcher.1.log")])
        state.processes[self.game].poll = lambda: 3
        self.assertEqual(logs()[1], row("launcher.log"))  # It was stopped, so it didn't fail.
        web_gui.logs.keep_failed(folder / "launcher.log")
        self.assertEqual(logs()[1], row("launcher.log", code=3))

    def test_log_folder_opens_or_says_where_it_is(self):
        route = "/api/actions/open-logs"
        self.request(route, {"path": self.path}, status=400)  # Only for games in the library.
        self.post_game("add")
        folder = self.state / "logs"
        with (mock.patch.object(web_gui.shutil, "which", return_value="/usr/bin/xdg-open") as which,
              mock.patch.object(sp, "Popen") as popen):
            self.assertIn("No logs yet", self.request(route, {"path": self.path})["message"])
            popen.assert_not_called()
            folder.mkdir(parents=True)
            wait = popen.return_value.wait
            for outcome, ok in ((0, True), (3, False)):
                wait.side_effect = [outcome]
                result = self.request(route, {"path": self.path})
                self.assertEqual(result["ok"], ok)
                self.assertEqual(popen.call_args.args[0], ["/usr/bin/xdg-open", str(folder)])
            self.assertIn(str(folder), result["message"])
            wait.side_effect = [sp.TimeoutExpired("xdg-open", 3), 0]
            self.assertTrue(self.request(route, {"path": self.path})["ok"])
            which.return_value = None
            self.assertIn(str(folder), self.request(route, {"path": self.path})["message"])

    def test_process_lifecycle_prevents_duplicate_play_or_cfg(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        with mock.patch.object(sp, "Popen") as popen:
            proc = popen.return_value
            proc.poll.return_value = None
            self.post_game("launch", mode="unknown", status=400)
            self.post_game("launch", mode="play")
            command = [sys.executable, str(web_gui.LAUNCHER_BIN), "--game", self.path]
            self.assertEqual(popen.call_args.args[0], command)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertFalse(popen.call_args.kwargs.get("shell"))
            self.assertEqual(self.request("/api/state")["running"], {self.path: "play"})
            self.assertTrue(self.log()["running"])
            self.assertFalse(self.log()["has_prefix"])
            self.prefix.mkdir(parents=True)
            (self.prefix / "user.reg").touch()
            self.assertTrue(self.log()["has_prefix"])
            self.post_game("launch", mode="cfg", status=409)
            self.post_game("remove", status=409)
            popen.assert_called_once()
            self.post_game("stop")
            proc.terminate.assert_called_once()
            proc.poll.return_value = 143
            self.assertEqual(self.log(), {"running": False, "exit_code": 143, "log": "", "logs": []})
            self.assertEqual(self.request("/api/state")["running"], {})
            self.post_game("stop")
            proc.terminate.assert_called_once()
            self.post_game("launch", mode="cfg")
            self.assertEqual(popen.call_args.args[0], command + ["--", "-cfg"])
            proc.poll.return_value = 0

    def test_audio_advice_is_shown_until_dismissed(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        info = game.GameInfo("LDJ", "A", "LDJ", self.game, {}, "")
        with mock.patch.object(game, "resolve_game", return_value=info):
            for _ in range(2):
                audio_health.record(self.state, audio_health.Session(1.0, "PipeWire", "", 32, 32, 600, 9))
            shown = self.request("/api/state")["games"][0]
            self.assertEqual(shown["audio_advice"], {"kind": "try", "preset": "balanced", "sessions": 2,
                                                     "frames": 64, "now": 32})
            self.request("/api/actions/dismiss-audio-advice", {"path": str(self.root / "other")}, status=400)
            self.request("/api/actions/try-audio-advice", {"path": self.path})
            shown = self.request("/api/state")["games"][0]
            self.assertEqual(shown["audio_advice"], {"kind": "next", "preset": "balanced", "frames": 64, "now": 32})
            self.request("/api/actions/dismiss-audio-advice", {"path": self.path})  # Cancels it.
            self.assertEqual(self.request("/api/state")["games"][0]["audio_advice"]["kind"], "try")
            self.request("/api/actions/dismiss-audio-advice", {"path": self.path})
            shown = self.request("/api/state")["games"][0]
            self.assertIsNone(shown["audio_advice"])
            before = web_gui._fingerprint(self.game)
            audio_health.record(self.state, audio_health.Session(4e9, "PipeWire", "", 64, 64, 600, 9))
            self.assertNotEqual(web_gui._fingerprint(self.game), before)
            config.save_game_config(self.state, config.GameConfig(audio_preset="balanced"))
            audio_health.record(self.state, audio_health.Session(4e9, "PipeWire", "", 64, 64, 600, 9))
            self.assertEqual(self.request("/api/state")["games"][0]["audio_advice"]["preset"], "safe")
            info.options["wasapishared"] = ""
            self.assertIsNone(self.request("/api/state")["games"][0]["audio_advice"])
            self.request("/api/actions/try-audio-advice", {"path": self.path})  # The page hasn't refreshed yet.
            del info.options["wasapishared"]
            self.assertEqual(self.request("/api/state")["games"][0]["audio_advice"]["kind"], "try")
            self.request("/api/actions/try-audio-advice", {"path": self.path})
            for preset in ("safe", "balanced"):
                self.post_game("config", config={"audio_preset": preset})
            self.assertEqual(self.request("/api/state")["games"][0]["audio_advice"]["kind"], "try")

    def test_automatic_choices_come_from_the_game(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        shown = self.request("/api/state")["games"][0]
        self.assertEqual((shown["default_audio_buffer"], shown["auto_audio"]), ("", "WASAPI"))
        info = game.GameInfo("LDJ", "A", "LDJ", self.game, {}, "")
        with (mock.patch.object(game, "resolve_game", return_value=info),
              mock.patch.object(audio, "find_pipewire_daemon", return_value=Path("bridge")),
              mock.patch.object(audio, "find_asio_dll", return_value=Path("driver")),
              mock.patch.object(audio, "pipewire_available", return_value=True) as available):
            shown = self.request("/api/state")["games"][0]
            self.assertEqual((shown["default_audio_buffer"], shown["auto_audio"]), ("32", "PipeWire ASIO"))
            self.state.mkdir(parents=True, exist_ok=True)
            (self.state / "asio-buffer").write_text("128\n")
            self.assertEqual(self.request("/api/state")["games"][0]["default_audio_buffer"], "128")
            available.return_value = False
            self.assertEqual(self.request("/api/state")["games"][0]["auto_audio"], "WASAPI")
            info.options["wasapishared"] = ""
            self.assertIn("spice2x", self.request("/api/state")["games"][0]["auto_audio"])

    def test_rate_and_touch_panel_allow_for_tdj_launch_arguments(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        info = game.GameInfo("LDJ", "A", "LDJ", self.game, {}, "")
        keys = ("auto_refresh", "refresh_by_mode", "has_subscreen", "subscreen_by_mode")
        for options, profile, expected in (
            ({}, "LDJ", (60, True, True, True)),
            ({"iidxtdj": ""}, "LDJ", (120, False, True, False)),
            ({"graphics-force-refresh": "144"}, "LDJ", (144, False, True, True)),
            ({"iidxnosub": ""}, "LDJ", (60, True, False, False)),
            ({}, None, (60, False, False, False)),  # Too old for TDJ mode.
        ):
            with self.subTest(options=options, profile=profile), mock.patch.object(
                    game, "resolve_game", return_value=info._replace(options=options, profile=profile, old_ldj=not profile)):
                shown = self.request("/api/state")["games"][0]
                self.assertEqual(tuple(shown[key] for key in keys), expected)

    @unittest.skipUnless(NODE, "Node.js is needed to label the settings")
    def test_automatic_choices_say_what_they_pick(self):
        _, page = self.request("/")
        code = page[page.index("function updateSettings(game)"):page.index("function selectGame(")]
        result = sp.run([NODE, "--input-type=module"], input="""
            import assert from "node:assert/strict";
            const nodes = {}, hasAmdgpu = false, syncFlagControls = () => {}, updateAdvancedBadge = syncFlagControls;
            const $ = id => nodes[id] ??= {querySelector: () => null};
            const field = value => { const label = {}; return {value, label, closest: () => label}; };
            const c = $("settings").elements = {panel: field(""), audio_preset: field(""), sub_refresh: field("keep"),
                guest: field(""), fps: field(""), gpu_profile: field("auto"), wine_effects: field(""), wine_keysounds: field(""), no_frame_pacing: field("")};
            let monitors = [{name: "DP-1", width: 2560, height: 1440, refresh_hz: 143.9},
                            {name: "DP-2", width: 1920, height: 1080, refresh_hz: 60},
                            {name: "DP-3", width: 1920, height: 1080, refresh_hz: 75}];
            const text = id => $(id).textContent;
        """ + code + """
            const game = {config: {}, default_audio_buffer: "32", auto_audio: "PipeWire ASIO", auto_refresh: 120, has_subscreen: true};
            updateSettings(game);
            assert.equal(text("audio-default"), "Default (32 frames)");
            assert.equal(text("backend-default"), "Automatic (PipeWire ASIO)");
            assert.equal(text("refresh-default"), "Automatic (120 Hz)");
            assert.equal(text("sub-refresh-default"), "Same as desktop (60 Hz)");
            assert.equal(text("orientation-default"), "Same as desktop (landscape)");
            assert.deepEqual([c.panel.label.hidden, c.audio_preset.label.hidden], [false, false]);
            assert.ok($("panel-hint").hidden);
            for (const [model, hidden] of [["LDJ", false], ["KFC", false], ["M39", false], ["MDX", true]]) {
                updateSettings({...game, model});
                assert.equal(c.no_frame_pacing.label.hidden, hidden, model);
            }
            c.no_frame_pacing.checked = true;
            updateSettings({...game, model: "MDX"});
            assert.equal(c.no_frame_pacing.label.hidden, false);  // Saved, so it can still be turned off.
            c.no_frame_pacing.checked = false;
            updateSettings({...game, auto_refresh: 60, refresh_by_mode: true, subscreen_by_mode: true});
            assert.equal(text("refresh-default"), "Automatic (120 Hz in TDJ, 60 Hz in LDJ)");
            assert.ok(!$("panel-hint").hidden);
            c.panel.value = "DP-3";
            updateSettings(game);
            assert.equal(text("sub-refresh-default"), "Same as desktop (75 Hz)");
            for (c.panel.value of ["DP-1", "gone"]) {
                updateSettings(game);
                assert.equal(text("sub-refresh-default"), "Same as desktop (60 Hz)");
            }
            c.panel.value = "DP-3";
            const other = {config: {}, default_audio_buffer: "", auto_audio: "WASAPI", auto_refresh: null, has_subscreen: false};
            updateSettings(other);
            assert.equal(text("refresh-default"), "Automatic (same as desktop, 144 Hz)");
            assert.deepEqual([c.panel.label.hidden, c.audio_preset.label.hidden], [false, true]);  // One is saved.
            c.panel.value = "";
            c.audio_preset.value = "safe";
            updateSettings(other);
            assert.deepEqual([c.panel.label.hidden, c.audio_preset.label.hidden], [true, false]);
            monitors = [];
            updateSettings(other);
            assert.equal(text("refresh-default"), "Automatic (same as desktop)");
        """, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(NODE, "Node.js is needed to try a buffer")
    def test_audio_advice_buttons(self):
        self.run_gui_script("""
            const calls = [];
            api = async (route, data) => { calls.push([route, data]); return {}; };
            flushSettings = async () => true;
            editSettings = field => calls.push(["edit", field.value]);
            refreshGame = async game => calls.push(["refresh", game.path]);
            playable();
            const advise = advice => { selected.audio_advice = advice; updateStatus(); };
            assert.equal($("audio-advice").hidden, true);
            const sizes = {preset: "balanced", frames: 64, now: 32};
            advise({kind: "try", sessions: 2, ...sizes});
            assert.equal($("audio-advice").hidden, false);
            assert.match($("audio-advice-text").textContent, /in 2 recent sessions. A larger audio buffer, 64 frames instead of 32,/);
            running.add(selected.path);
            updateStatus();
            assert.equal($("audio-advice").hidden, true);
            running.clear();
            updateStatus();
            $("audio-try").onclick();
            const buttons = ["audio-try", "audio-keep", "audio-dismiss", "play", "cfg", "remove"];
            assert.deepEqual(buttons.filter(id => !$(id).disabled), []);  // Play waits for the choice.
            await tick();
            assert.equal($("audio-try").disabled, false);
            assert.equal($("play").disabled, false);
            assert.deepEqual(calls.splice(0), [["actions/try-audio-advice", {path: selected.path}], ["refresh", selected.path]]);
            advise({kind: "next", ...sizes});
            assert.match($("audio-advice-title").textContent, /next launch uses/);
            assert.deepEqual([$("audio-try").hidden, $("audio-keep").hidden, $("audio-dismiss").textContent], [true, true, "Cancel"]);
            advise({kind: "keep", ...sizes});
            assert.equal(visible("audio-try", "audio-keep"), "audio-keep");
            assert.equal($("audio-dismiss").textContent, "Go Back to 32");
            $("audio-keep").onclick();
            await tick();
            assert.deepEqual(calls.pop(), ["edit", "balanced"]);
            $("audio-dismiss").onclick();
            await tick();
            assert.deepEqual(calls, [["actions/dismiss-audio-advice", {path: selected.path}], ["refresh", selected.path]]);
            advise(null);
            assert.equal($("audio-advice").hidden, true);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_a_crash_opens_its_log(self):
        self.run_gui_script("""
            playable();
            capabilities.can_diagnostics = true;
            let result = {running: true, logs: [{name: "launcher.log", mode: "play", ended: 5, live: true}], log: "I:a: b"};
            api = async url => url.startsWith("games/log") ? result : {...selected};
            const log = exit_code => result = {running: false, exit_code, log: "F:a: b",
                logs: [{name: "launcher.log", mode: "play", ended: 5, ...(exit_code ? {failed: true, exit_code} : {})}]};
            const begin = async () => { running.add(selected.path); updateStatus(); await readLog(selected.path); };
            await begin();
            assert.equal(visible("settings-panel", "logs-panel"), "settings-panel");
            assert.equal($("log-status").textContent, "Updates while you play");
            log(3);
            checksOpen = true;
            await readLog(selected.path);
            assert.ok($("checks").hidden);  // Nothing could close it here.
            assert.equal(visible("crash", "settings-panel", "logs-panel", "diagnostics"), "crash logs-panel");
            assert.equal($("crash-title").textContent, "Cabinet closed unexpectedly");
            assert.equal($("log-status").textContent, "Exit code 3");
            assert.match($("sessions").textContent, /Crashed/);
            $("crash-dismiss").onclick();
            assert.equal(visible("crash", "logs-panel", "diagnostics"), "logs-panel diagnostics");

            // Closing it from here or from the game isn't a crash.
            showTab("settings");
            result = {...result, running: true};
            await begin();
            stopping.add(selected.path);
            log(143);
            await readLog(selected.path);
            assert.equal(visible("crash", "settings-panel", "logs-panel"), "settings-panel");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_another_games_log_can_load_while_one_is_still_loading(self):
        self.run_gui_script("""
            playable();
            showSettings = () => {};
            const other = {...selected, path: "/other", name: "Other"}, waiting = {};
            games.push(other);
            api = url => url.startsWith("games/log")
                ? new Promise(done => waiting[new URLSearchParams(url.split("?")[1]).get("path")] = log => done({running: false, logs: [{name: "launcher.log", ended: 1}], log}))
                : Promise.resolve({});
            const first = selected;
            $("refresh").onclick();
            crashes.add(other.path);
            selectGame(other);
            waiting["/other"]("I:b: other");
            await tick();
            waiting[first.path]("I:a: first");
            await tick();
            assert.match($("log").textContent, /other/);
            assert.equal(visible("log-tools", "logs-panel"), "log-tools logs-panel");
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_a_hint_stays_hidden_during_a_refresh(self):
        self.run_gui_script("""
            let finish;
            selected.hidden_hints = [];
            api = () => new Promise(done => finish = done);
            const refreshing = refreshGame(selected);
            const answer = finish;
            const hiding = hideHint("configure");
            finish({hidden_hints: ["configure"]});
            await hiding;
            answer({name: "New", hidden_hints: []});
            await refreshing;
            assert.equal(selected.name, "New");
            assert.deepEqual(selected.hidden_hints, ["configure"]);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_log_colours_come_from_the_level_letter_only(self):
        self.run_gui_script("""
            const paint = line => {
                paintLog($("log"), line);
                const [row] = $("log").children;
                assert.equal(row.textContent.replace(/\\s+/g, " ").trim().endsWith(line.replace(/^.*?(?=[IMWF]:)/, "").trim()), true);
                return row.className;
            };
            assert.equal(paint("W:audio: late"), "W");
            assert.equal(paint("[2026/01/01 00:00:00] F:audio: gone"), "F");
            assert.equal(paint("10:00:01 I:game: fatal error, warning"), "");
            assert.equal(paint("M:game: W:x"), "");
            assert.equal(paint("Failed to load F:/games"), "none");
            paintLog($("log"), "a\\n\\nb");
            assert.equal($("log").children.length, 3);
            paintLog($("log"), "I:x\\n".repeat(200000));
            assert.equal($("log").children.length, 200001);
        """)

    @unittest.skipUnless(NODE, "Node.js is needed to exercise the page")
    def test_tabs_work_with_the_arrow_keys(self):
        self.run_gui_script("""
            playable();
            showLog = async () => {};
            const press = async (id, key) => { $(id + "-tab").onkeydown({key, preventDefault() {}}); await tick(); };
            const open = () => [visible("settings-panel", "logs-panel"), document.activeElement?.id,
                                $("settings-tab").tabIndex, $("logs-tab").tabIndex, $("logs-tab").attributes["aria-selected"]];
            await press("settings", "ArrowRight");
            assert.deepEqual(open(), ["logs-panel", "logs-tab", -1, 0, "true"]);
            await press("logs", "Home");
            assert.deepEqual(open(), ["settings-panel", "settings-tab", 0, -1, "false"]);
            selected.folder_missing = true;  // Then only its logs are left.
            updateStatus();
            await press("logs", "ArrowLeft");
            assert.equal(open()[0], "logs-panel");
        """)

    def test_mode_problem_comes_only_from_the_current_launch(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        log = self.state / "logs/launcher.log"
        log.parent.mkdir(parents=True)
        log.write_text("W:iidx: game is using LDJ I/O but spice TDJ mode is turned on!\n")
        os.utime(log, (1, 1))
        self.assertNotIn("mode_problem", self.log())
        with (mock.patch.object(sp, "Popen") as popen,
              mock.patch.object(web_gui, "diagnostics", diagnostics)):
            popen.return_value.poll.return_value = None
            self.post_game("launch", mode="play")
            self.assertNotIn("mode_problem", self.log())  # Still the previous launch's log.
            now = time.time() + 1  # File times can lag slightly behind time.time().
            os.utime(log, (now, now))
            self.assertIn("Force TDJ Mode", self.log()["mode_problem"])
            popen.return_value.poll.return_value = 0
            self.assertIn("Force TDJ Mode", self.log()["mode_problem"])
            log.write_text("M:iidx: i/o mode validation passed\n")
            os.utime(log, (now, now))
            self.assertEqual(self.log()["mode_problem"], "")

    def test_concurrent_launches_share_one_process(self):
        (self.game / "spice64.exe").touch()
        self.post_game("add")
        alias = self.root / "alias"
        alias.symlink_to(self.game)
        barrier = threading.Barrier(2)

        def launch(path):
            barrier.wait(timeout=3)
            connection = HTTPConnection(*self.server.server_address, timeout=4)
            try:
                connection.request("POST", "/api/games/launch", json.dumps({"path": str(path), "mode": "play"}),
                                   {"X-Spice2Tux-Token": self.server.state.token})
                with connection.getresponse() as response:
                    return response.status
            finally:
                connection.close()

        with mock.patch.object(sp, "Popen") as popen, ThreadPoolExecutor(max_workers=2) as pool:
            popen.return_value.poll.return_value = None
            self.assertEqual(sorted(pool.map(launch, [self.game, alias])), [200, 409])
            popen.assert_called_once()

    def test_capabilities_and_all_actions_when_absent_and_present(self):
        actions = ["install-dxvk", "switch-dxvk", "install-directx", "install-lavfilters", "fix-card-reader", "create-shortcut", "add-to-steam"]
        caps = ["can_install_dxvk", "can_install_directx", "can_install_lavfilters", "can_install_spice2x", "can_install_nvidia_stubs",
                "can_fix_card_reader", "can_fix_lights", "can_diagnostics", "can_shortcuts", "can_choose_wine"]
        self.assertEqual(self.request("/api/state")["capabilities"],
                         dict.fromkeys(caps, False))
        for action in actions + ["install-spice2x", "install-nvidia-stubs", "fix-lights"]:
            self.request("/api/actions/" + action, {}, status=501)
        self.post_game("add")
        self.post_game("config", config={"name": "My Cabinet"})
        with (mock.patch.object(web_gui, "runtime_setup", mock.Mock()) as runtime,
              mock.patch.object(web_gui, "diagnostics", mock.Mock()) as diagnostics,
              mock.patch.object(web_gui, "shortcuts", mock.Mock()) as shortcuts,
              mock.patch.object(web_gui.pcsc, "inspect") as inspect):
            runtime.install_dxvk.return_value = (Path("d3d9.dll"), "v3.2")
            runtime.switch_dxvk.return_value = "3.1"
            diagnostics.apply_card_reader_fix.return_value = (True, "Reconnect the reader and run --check.")
            shortcuts.is_steam_running.return_value = False
            self.assertEqual(self.request("/api/state")["capabilities"],
                             dict.fromkeys(caps, True))
            for action in actions:
                data = {"path": self.path, "place": "menu"}
                result = self.request("/api/actions/" + action, data)
                self.assertTrue(result["ok"])
                self.assertNotIn("--check", result["message"])
            runtime.install_dxvk.assert_called_once_with(config.runtime_dir())
            runtime.switch_dxvk.assert_called_once_with(config.runtime_dir())
            runtime.install_directx.assert_called_once_with(config.runtime_dir())
            runtime.install_lavfilters.assert_called_once_with(config.runtime_dir())
            diagnostics.apply_card_reader_fix.assert_called_once_with(inspect.return_value, [])
            shortcuts.create_desktop_shortcut.assert_called_once_with(
                self.game, "My Cabinet", web_gui.LAUNCHER_BIN, menu=True, desktop_copy=False)
            shortcuts.is_steam_running.assert_called_once_with()
            shortcuts.add_to_steam.assert_called_once_with(
                self.game, "My Cabinet", web_gui.LAUNCHER_BIN, check_running=False)
            runtime.install_dxvk.side_effect = RuntimeError("Download failed")
            self.assertIn("Download failed", self.request("/api/actions/install-dxvk", {}, status=500)["error"])

    def test_shortcut_destinations_and_messages(self):
        self.post_game("add")
        route = "/api/actions/create-shortcut"
        desktop = self.root / "Desktop"
        with mock.patch.object(web_gui, "shortcuts", shortcuts):
            self.request(route, {"path": self.path}, status=400)
            missing = self.request(route, {"path": self.path, "place": "desktop"})
            self.assertFalse(missing["ok"])
            self.assertIn(str(desktop), missing["message"])
            desktop.mkdir()
            self.assertEqual(self.request(route, {"path": self.path, "place": "desktop"}),
                             {"ok": True, "message": "Added to your desktop."})
            copy, = desktop.iterdir()
            self.assertFalse((self.root / "data/applications").exists())
            self.assertEqual(self.request(route, {"path": self.path, "place": "menu"}),
                             {"ok": True, "message": "Added to your applications menu."})
            entry, = (self.root / "data/applications").glob("*.desktop")
            self.assertEqual(copy.read_bytes(), entry.read_bytes())
        self.assertEqual(list(self.game.iterdir()), [])

    def test_running_steam_returns_notice_without_writing(self):
        self.post_game("add")
        with (mock.patch.object(web_gui, "shortcuts", shortcuts),
              mock.patch.object(shortcuts, "is_steam_running", return_value=True),
              mock.patch.object(shortcuts, "add_to_steam") as add):
            result = self.request("/api/actions/add-to-steam", {"path": self.path})
            self.assertEqual(result, {"ok": False, "message": shortcuts.STEAM_RUNNING_MESSAGE})
            add.assert_not_called()
        self.assertEqual(list(self.game.iterdir()), [])

    def test_shutdown(self):
        self.assertTrue(self.request("/api/shutdown", {})["ok"])
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.server.fileno(), -1)

    def open_window(self):
        connection = HTTPConnection(*self.server.server_address, timeout=4)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/window", headers={"X-Spice2Tux-Token": self.server.state.token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        return connection, response

    @staticmethod
    def close_window(window):
        for part in reversed(window):
            part.close()

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_exits_after_last_window_closes(self):
        state = self.server.state
        with mock.patch.object(web_gui, "WINDOW_GRACE", 0.2):
            self.assertFalse(state.abandoned())  # No browser has connected yet.
            first, second = self.open_window(), self.open_window()
            self.wait_for(lambda: state.windows == 2)
            self.close_window(first)
            self.wait_for(lambda: state.windows == 1)
            time.sleep(0.3)
            self.assertFalse(state.abandoned())
            self.close_window(second)
            self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())

    def test_stays_open_for_reloads_games_and_requests(self):
        state = self.server.state
        with mock.patch.object(web_gui, "WINDOW_GRACE", 60):
            self.close_window(self.open_window())
            self.wait_for(lambda: state.idle_since is not None)
            self.assertFalse(state.abandoned())
        state.idle_since -= 60
        proc = mock.Mock()
        proc.poll.return_value = None
        # Keep the watchdog from acting between the checks below.
        with mock.patch.object(self.server, "shutdown"):
            state.processes[self.game] = proc
            self.assertFalse(state.abandoned())
            proc.poll.return_value = 0
            state.requests = 1
            self.assertFalse(state.abandoned())
            state.requests = 0
            self.assertTrue(state.abandoned())

    def test_window_connection_needs_the_session_token(self):
        self.request("/api/window", auth=False, status=403)
        self.assertEqual(self.server.state.windows, 0)


class EntryPointTests(IsolatedLibrary):
    def setUp(self):
        super().setUp()
        self.serve = self.stack.enter_context(mock.patch.object(web_gui, "serve_gui", return_value=0))
        self.stack.enter_context(mock.patch.object(cli.signal, "signal"))
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)

    def test_explicit_gui_by_saved_name_and_passthrough(self):
        self.assertEqual(cli.parse_cli(["--gui", "--", "--gui"]), ({"gui": True}, ["--gui"]))
        self.assertEqual(cli.parse_cli(["--setup"]), ({"setup": True}, []))
        self.assertIn("--gui", cli.FLAGS_HELP)
        self.assertEqual(cli.main(["--gui"]), 0)
        self.serve.assert_called_once_with(initial_game=None)
        config.register_game(self.game, "My Game")
        self.assertEqual(cli.main(["--game", "my game", "--gui"]), 0)
        self.serve.assert_called_with(initial_game=self.game)

    def test_empty_argv(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([]), 0)
        self.assertEqual(output.getvalue(), commands.help_text())
        self.serve.assert_not_called()
        for name in ("DISPLAY", "WAYLAND_DISPLAY"):
            with mock.patch.dict(os.environ, {name: ":1"}):
                self.assertEqual(cli.main([]), 0)
                self.serve.assert_called_once_with()
                self.serve.reset_mock()
        with mock.patch.object(cli, "run", return_value=0) as run:
            cli.main(["--"])
            run.assert_called_once_with({}, [])

    def test_initial_game_registered_and_selected(self):
        config.register_game(self.root / "other", "Other")
        with mock.patch.object(display, "list_monitors", return_value={}):
            state = web_gui.LauncherState(self.game).state()
        self.assertEqual(state["selected"], self.path)
        # The saved order stays as it is.
        self.assertEqual([item["name"] for item in state["games"]][0], "Other")
        self.assertFalse(state["games"][1]["has_spice_exe"])
        self.assertEqual(config.load_registry()[0].name, "Other")

    def test_app_window_and_fallbacks(self):
        url = "http://127.0.0.1:1234/"
        with (mock.patch.object(web_gui.shutil, "which") as which, mock.patch.object(sp, "Popen") as popen,
              mock.patch.object(web_gui.webbrowser, "open", return_value=True) as fallback):
            which.side_effect = lambda name: "/bin/" + name if name in ("brave", "xdg-open") else None
            self.assertTrue(web_gui.open_ui_window(url))
            popen.assert_called_once_with(["/bin/brave", "--app=" + url, "--new-window"],
                                          stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, start_new_session=True)
            popen.side_effect = [OSError(), mock.Mock()]
            self.assertTrue(web_gui.open_ui_window(url))
            self.assertEqual(popen.call_args.args[0], ["/bin/xdg-open", url])
            fallback.assert_not_called()
            which.side_effect = None
            which.return_value = None
            self.assertTrue(web_gui.open_ui_window(url))
            fallback.assert_called_once_with(url)

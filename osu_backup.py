#!/usr/bin/env python3

import os
import queue
import shutil
import sys
import threading
import time
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "osu! Backup"
AUTHOR = "K1FF1R41K"
GITHUB_URL = "https://github.com/K1FF1R41K/osu-backup"
BACKUP_DIRNAME = "osu_backup"


# =====================================================================
#  Ядро (не зависит от окна)
# =====================================================================

class Ctx:
    """Связь между рабочим потоком и окном."""

    def __init__(self, q, cancel, workers):
        self.q = q
        self.cancel = cancel
        self.workers = workers

    def log(self, msg):
        self.q.put(("log", msg))

    def progress(self, done, total, label):
        self.q.put(("progress", done, total, label))


def find_default_osu_dir():
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "osu!")
    candidates += [Path("C:/osu!"), Path("D:/osu!"), Path.home() / "osu!"]
    for c in candidates:
        if looks_like_osu_dir(c):
            return c
    return None


def looks_like_osu_dir(p: Path):
    return p.is_dir() and ((p / "Songs").is_dir() or (p / "osu!.exe").is_file())


def pack_folder(src: Path, dst: Path):
    """Содержимое папки src -> zip dst (файлы лежат в корне архива)."""
    tmp = dst.with_name(dst.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6,
                             strict_timestamps=False) as zf:
            for root, _dirs, files in os.walk(src):
                for name in files:
                    full = Path(root) / name
                    zf.write(full, full.relative_to(src).as_posix())
        tmp.replace(dst)
    finally:
        if tmp.exists():
            tmp.unlink()


def extract_archive(arc: Path, dest: Path):
    """Распаковать архив в dest (через временную папку, чтобы не оставлять половинок)."""
    tmp = dest.with_name(dest.name + ".part")
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        with zipfile.ZipFile(arc) as zf:
            zf.extractall(tmp)  # zipfile сам вычищает опасные пути (../ и т.п.)
        tmp.rename(dest)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def run_parallel(ctx, items, fn, label):
    """Выполнить fn(item) для каждого элемента в нескольких потоках."""
    total = len(items)
    ok = skipped = 0
    errors = []
    ctx.progress(0, total, label)

    def wrapped(it):
        if ctx.cancel.is_set():
            return "cancel"
        return fn(it)

    pool = ThreadPoolExecutor(max_workers=ctx.workers)
    try:
        futs = {pool.submit(wrapped, it): it for it in items}
        for i, fut in enumerate(as_completed(futs), 1):
            it = futs[fut]
            try:
                st = fut.result()
                if st == "ok":
                    ok += 1
                elif st == "skip":
                    skipped += 1
            except Exception as e:  # noqa: BLE001
                errors.append(it.name)
                ctx.log(f"  ! {it.name}: {e}")
            ctx.progress(i, total, label)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return ok, skipped, errors


def has_osu_files(folder: Path):
    try:
        return any(f.suffix.lower() == ".osu" for f in folder.iterdir() if f.is_file())
    except OSError:
        return False


# ---------------------------- БЭКАП ----------------------------------

EXTRA_FILES = ("collection.db", "scores.db")


def backup_extras(ctx, osu_dir: Path, out: Path):
    dst = out / "Extras"
    dst.mkdir(parents=True, exist_ok=True)
    ctx.log("Копирую коллекции, рекорды, настройки, реплеи...")
    for name in EXTRA_FILES:
        f = osu_dir / name
        if f.is_file():
            shutil.copy2(f, dst / name)
            ctx.log(f"  + {name}")
    for cfg in osu_dir.glob("osu!.*.cfg"):
        shutil.copy2(cfg, dst / cfg.name)
        ctx.log(f"  + {cfg.name}")
    replays = osu_dir / "Replays"
    if replays.is_dir():
        shutil.copytree(replays, dst / "Replays", dirs_exist_ok=True)
        ctx.log("  + Replays/")


def make_bundle(ctx, out: Path):
    bundle = out.parent / f"{out.name}_{time.strftime('%Y-%m-%d')}.zip"
    ctx.log(f"Собираю общий архив {bundle.name} ...")
    files = [Path(r) / n for r, _d, fs in os.walk(out) for n in fs]
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_STORED, allowZip64=True,
                         strict_timestamps=False) as zf:
        for i, f in enumerate(files, 1):
            if ctx.cancel.is_set():
                break
            zf.write(f, f.relative_to(out).as_posix())
            if i % 100 == 0 or i == len(files):
                ctx.progress(i, len(files), "Общий архив")
    ctx.log(f"Общий архив: {bundle}")


def do_backup(ctx, osu_dir: Path, dest_root: Path, opts):
    out = dest_root / BACKUP_DIRNAME
    out.mkdir(parents=True, exist_ok=True)
    ctx.log(f"Папка osu!: {osu_dir}")
    ctx.log(f"Бэкап в:    {out}\n")
    total_errors = 0
    t0 = time.time()

    stages = []
    if opts["songs"]:
        stages.append(("Карты", osu_dir / "Songs", out / "Beatmaps", ".osz", has_osu_files))
    if opts["skins"]:
        stages.append(("Скины", osu_dir / "Skins", out / "Skins", ".osk",
                       lambda p: any(p.iterdir())))

    for label, src, dst_dir, ext, validator in stages:
        if ctx.cancel.is_set():
            break
        if not src.is_dir():
            ctx.log(f"! Папка не найдена: {src}")
            continue
        dst_dir.mkdir(parents=True, exist_ok=True)
        folders = sorted(d for d in src.iterdir() if d.is_dir())
        ctx.log(f"[{label}] папок: {len(folders)}")

        def job(folder, dst_dir=dst_dir, ext=ext, validator=validator):
            dst = dst_dir / (folder.name + ext)
            if dst.exists() or not validator(folder):
                return "skip"
            pack_folder(folder, dst)
            return "ok"

        ok, skipped, errors = run_parallel(ctx, folders, job, label)
        total_errors += len(errors)
        ctx.log(f"[{label}] создано: {ok}, пропущено: {skipped}, ошибок: {len(errors)}\n")

    if opts["extras"] and not ctx.cancel.is_set():
        backup_extras(ctx, osu_dir, out)
    if opts["bundle"] and not ctx.cancel.is_set():
        make_bundle(ctx, out)

    status = "Отменено" if ctx.cancel.is_set() else "Готово"
    ctx.log(f"\n{status} за {time.time() - t0:.1f} с")
    return total_errors


# ------------------------- ВОССТАНОВЛЕНИЕ ----------------------------

def resolve_backup_dir(p: Path):
    """Пользователь мог выбрать как osu_backup, так и папку выше."""
    for cand in (p, p / BACKUP_DIRNAME):
        if any((cand / n).is_dir() for n in ("Beatmaps", "Skins", "Extras")):
            return cand
    return None


def restore_extras(ctx, extras: Path, osu_dir: Path):
    ctx.log("Восстанавливаю коллекции, рекорды, настройки, реплеи...")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for f in extras.iterdir():
        if f.is_file():
            target = osu_dir / f.name
            if target.exists():
                target.rename(target.with_name(f"{target.name}.bak-{stamp}"))
            shutil.copy2(f, target)
            ctx.log(f"  + {f.name}")
    if (extras / "Replays").is_dir():
        shutil.copytree(extras / "Replays", osu_dir / "Replays", dirs_exist_ok=True)
        ctx.log("  + Replays/")


def do_restore(ctx, backup_dir: Path, osu_dir: Path, opts):
    ctx.log(f"Бэкап:       {backup_dir}")
    ctx.log(f"Папка osu!:  {osu_dir}\n")
    osu_dir.mkdir(parents=True, exist_ok=True)
    total_errors = 0
    t0 = time.time()

    stages = []
    if opts["songs"]:
        stages.append(("Карты", backup_dir / "Beatmaps", ".osz", osu_dir / "Songs"))
    if opts["skins"]:
        stages.append(("Скины", backup_dir / "Skins", ".osk", osu_dir / "Skins"))

    for label, src, ext, dst_root in stages:
        if ctx.cancel.is_set():
            break
        if not src.is_dir():
            ctx.log(f"! В бэкапе нет папки {src.name}")
            continue
        dst_root.mkdir(parents=True, exist_ok=True)
        archives = sorted(f for f in src.iterdir() if f.is_file() and f.suffix.lower() == ext)
        ctx.log(f"[{label}] архивов: {len(archives)}")

        def job(arc, dst_root=dst_root):
            dest = dst_root / arc.stem
            if dest.exists():
                return "skip"
            extract_archive(arc, dest)
            return "ok"

        ok, skipped, errors = run_parallel(ctx, archives, job, label)
        total_errors += len(errors)
        ctx.log(f"[{label}] восстановлено: {ok}, уже были: {skipped}, ошибок: {len(errors)}\n")

    if opts["extras"] and (backup_dir / "Extras").is_dir() and not ctx.cancel.is_set():
        restore_extras(ctx, backup_dir / "Extras", osu_dir)

    status = "Отменено" if ctx.cancel.is_set() else "Готово"
    ctx.log(f"\n{status} за {time.time() - t0:.1f} с")
    if not ctx.cancel.is_set():
        ctx.log("Запусти osu! — при первом старте он пересканирует Songs, это может занять время.")
    return total_errors


# =====================================================================
#  Окно
# =====================================================================

class ToolTip:
    """Всплывающая подсказка при наведении мыши на виджет."""

    def __init__(self, widget, text, delay=450):
        self.widget, self.text, self.delay = widget, text, delay
        self.tip = None
        self.job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel_job()
        self.job = self.widget.after(self.delay, self._show)

    def _cancel_job(self):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None

    def _show(self):
        if self.tip:
            return
        x = self.widget.winfo_pointerx() + 14
        y = self.widget.winfo_pointery() + 18
        self.tip = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        try:
            tw.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(tw, text=self.text, justify="left", wraplength=340,
                 background="#ffffe1", foreground="#000000", relief="solid",
                 borderwidth=1, padx=6, pady=4).pack()
        tw.update_idletasks()
        w, h = tw.winfo_reqwidth(), tw.winfo_reqheight()
        sw, sh = tw.winfo_screenwidth(), tw.winfo_screenheight()
        x = max(0, min(x, sw - w - 8))
        if y + h > sh - 8:
            y = self.widget.winfo_pointery() - h - 8
        tw.wm_geometry(f"+{x}+{y}")

    def _hide(self, _e=None):
        self._cancel_job()
        if self.tip:
            self.tip.destroy()
            self.tip = None


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_TITLE} — by {AUTHOR}")
        self.geometry("720x620")
        self.minsize(640, 560)

        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None

        # --- переменные
        default = find_default_osu_dir()
        self.b_osu = tk.StringVar(value=str(default) if default else "")
        self.b_out = tk.StringVar()
        self.b_songs = tk.BooleanVar(value=True)
        self.b_skins = tk.BooleanVar(value=True)
        self.b_extras = tk.BooleanVar(value=True)
        self.b_bundle = tk.BooleanVar(value=False)

        self.r_backup = tk.StringVar()
        self.r_osu = tk.StringVar()
        self.r_songs = tk.BooleanVar(value=True)
        self.r_skins = tk.BooleanVar(value=True)
        self.r_extras = tk.BooleanVar(value=True)

        self._load_icons()
        self._build_ui()
        self.after(100, self._poll)

    # ---------------- интерфейс ----------------

    def _load_icons(self):
        self.icons = {}
        for name, b64 in ICON_DATA.items():
            try:
                self.icons[name] = tk.PhotoImage(data=b64)
            except tk.TclError:
                pass
        if "app" in self.icons:
            try:
                self.iconphoto(True, self.icons["app"])  # иконка окна
            except tk.TclError:
                pass

    def _ic(self, name):
        return self.icons.get(name, "")

    def _check(self, parent, row, text, var, icon, tip):
        cb = ttk.Checkbutton(parent, text=" " + text, variable=var,
                             image=self._ic(icon), compound="left")
        cb.grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=6)
        ToolTip(cb, tip)
        return cb

    def _build_ui(self):
        pad = {"padx": 10, "pady": 6}
        nb = ttk.Notebook(self)
        nb.pack(fill="x", padx=10, pady=(10, 0))

        # --- вкладка «Бэкап»
        t1 = ttk.Frame(nb)
        nb.add(t1, text=" Создать бэкап ", image=self._ic("backup"), compound="left")
        t1.columnconfigure(1, weight=1)
        self._path_row(
            t1, 0, "Папка osu!:", self.b_osu, "osu",
            "Укажи папку, где установлена игра osu! (stable).\n"
            "В ней лежат osu!.exe и папки Songs и Skins.\n"
            "Обычно это C:\\Users\\<имя>\\AppData\\Local\\osu!")
        self._path_row(
            t1, 1, "Сохранить бэкап в:", self.b_out, "disk",
            "Куда сохранить бэкап. Внутри создастся папка osu_backup.\n"
            "Лучше выбрать другой диск или флешку: если сломается "
            "диск с игрой, бэкап должен остаться целым.")
        self._check(t1, 2, "Карты: Songs → .osz", self.b_songs, "songs",
                    "Каждая папка из Songs упаковывается в отдельный файл .osz.")
        self._check(t1, 3, "Скины: Skins → .osk", self.b_skins, "skins",
                    "Каждая папка из Skins упаковывается в отдельный файл .osk.")
        self._check(t1, 4, "Коллекции, рекорды (scores.db), реплеи и настройки",
                    self.b_extras, "extras",
                    "Копируются collection.db, scores.db, osu!.<ник>.cfg и папка Replays.\n"
                    "В .osz и .osk этого нет, поэтому без этой галочки коллекции и рекорды пропадут.")
        self._check(t1, 5, "Дополнительно собрать всё в один .zip-архив", self.b_bundle, "bundle",
                    "Помимо папки osu_backup создаётся один общий .zip со всем бэкапом.\n"
                    "Удобно, чтобы перекинуть всё одним файлом, но нужно больше места на диске.")
        self.btn_backup = ttk.Button(t1, text=" Создать бэкап", image=self._ic("backup"),
                                     compound="left", command=self.start_backup)
        self.btn_backup.grid(row=6, column=0, columnspan=3, sticky="e", **pad)
        ToolTip(self.btn_backup, "Начать создание бэкапа.\nУже готовые архивы пропускаются, "
                                 "поэтому повторный запуск быстрее.")

        # --- вкладка «Восстановление»
        t2 = ttk.Frame(nb)
        nb.add(t2, text=" Восстановить ", image=self._ic("restore"), compound="left")
        t2.columnconfigure(1, weight=1)
        self._path_row(
            t2, 0, "Папка с бэкапом:", self.r_backup, "archive",
            "Укажи папку osu_backup, которую создала программа при бэкапе "
            "(или папку, в которой она лежит).\n"
            "Внутри должны быть папки Beatmaps, Skins или Extras.")
        self._path_row(
            t2, 1, "Папка osu! (новая):", self.r_osu, "osu",
            "Куда восстановить: папка новой установки osu!.\n"
            "Если такой папки ещё нет, она будет создана.\n"
            "Карты попадут в Songs, скины в Skins.")
        self._check(t2, 2, "Карты (.osz → Songs)", self.r_songs, "songs",
                    "Каждый .osz из бэкапа распаковывается в отдельную папку внутри Songs.\n"
                    "Карты, которые там уже есть, пропускаются.")
        self._check(t2, 3, "Скины (.osk → Skins)", self.r_skins, "skins",
                    "Каждый .osk из бэкапа распаковывается в отдельную папку внутри Skins.")
        self._check(t2, 4, "Коллекции, рекорды, реплеи и настройки", self.r_extras, "extras",
                    "Возвращаются collection.db, scores.db, настройки и Replays.\n"
                    "Если такие файлы уже есть, старые переименовываются в .bak-…, а не удаляются.")
        warn = ttk.Label(t2, text=" Перед восстановлением закрой osu!.", foreground="#a33",
                         image=self._ic("cancel"), compound="left")
        warn.grid(row=5, column=0, columnspan=3, sticky="w", **pad)
        ToolTip(warn, "Пока osu! запущен, он может перезаписать восстановленные файлы.")
        self.btn_restore = ttk.Button(t2, text=" Восстановить", image=self._ic("restore"),
                                      compound="left", command=self.start_restore)
        self.btn_restore.grid(row=6, column=0, columnspan=3, sticky="e", **pad)
        ToolTip(self.btn_restore, "Начать восстановление карт, скинов и остальных файлов из бэкапа.")

        # --- подвал: автор и ссылка на GitHub
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", padx=10, pady=(0, 8))
        ttk.Label(footer, text=f"Автор: {AUTHOR}").pack(side="left")
        link_font = tkfont.nametofont("TkDefaultFont").copy()
        link_font.configure(underline=True)
        link = tk.Label(footer, text="GitHub: K1FF1R41K/osu-backup", fg="#1a6fd1",
                        cursor="hand2", font=link_font)
        link.pack(side="right")
        link.bind("<Button-1>", lambda _e: webbrowser.open(GITHUB_URL))
        ToolTip(link, "Открыть страницу проекта на GitHub")

        # --- прогресс и лог
        bottom = ttk.Frame(self)
        bottom.pack(fill="both", expand=True, padx=10, pady=10)
        self.status = tk.StringVar(value="Ожидание")
        row = ttk.Frame(bottom)
        row.pack(fill="x")
        ttk.Label(row, textvariable=self.status).pack(side="left")
        self.btn_cancel = ttk.Button(row, text=" Отмена", image=self._ic("cancel"),
                                     compound="left", command=self.cancel.set, state="disabled")
        self.btn_cancel.pack(side="right")
        ToolTip(self.btn_cancel, "Остановить текущую операцию. Уже готовые файлы останутся.")
        self.bar = ttk.Progressbar(bottom, mode="determinate")
        self.bar.pack(fill="x", pady=6)

        box = ttk.Frame(bottom)
        box.pack(fill="both", expand=True)
        self.log_text = tk.Text(box, height=12, state="disabled", wrap="word")
        sb = ttk.Scrollbar(box, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _path_row(self, parent, row, label, var, icon, tip):
        lbl = ttk.Label(parent, text=" " + label, image=self._ic(icon), compound="left")
        lbl.grid(row=row, column=0, sticky="w", padx=10, pady=6)
        ent = ttk.Entry(parent, textvariable=var)
        ent.grid(row=row, column=1, sticky="ew", pady=6)
        btn = ttk.Button(parent, text=" Обзор…", image=self._ic("folder"), compound="left",
                         command=lambda: self._browse(var))
        btn.grid(row=row, column=2, padx=10, pady=6)
        for w in (lbl, ent):
            ToolTip(w, tip)
        ToolTip(btn, "Выбрать папку в проводнике")

    def _browse(self, var):
        start = var.get() or None
        path = filedialog.askdirectory(initialdir=start, title="Выбери папку")
        if path:
            var.set(os.path.normpath(path))

    # ---------------- запуск задач ----------------

    def start_backup(self):
        osu = Path(self.b_osu.get().strip())
        out = Path(self.b_out.get().strip()) if self.b_out.get().strip() else None
        if not looks_like_osu_dir(osu):
            return messagebox.showerror(APP_TITLE, "Не похоже на папку osu!.\n"
                                        "Выбери папку, где лежат Songs и osu!.exe.")
        if out is None:
            return messagebox.showerror(APP_TITLE, "Укажи, куда сохранить бэкап.")
        if not (self.b_songs.get() or self.b_skins.get() or self.b_extras.get()):
            return messagebox.showerror(APP_TITLE, "Ничего не выбрано для бэкапа.")
        d1, d2 = os.path.splitdrive(str(osu.resolve()))[0], os.path.splitdrive(str(out.resolve()))[0]
        if d1 and d1.lower() == d2.lower():
            if not messagebox.askyesno(APP_TITLE, "Бэкап сохраняется на том же диске, что и osu!.\n"
                                       "Если диск сломается или его сотрут, пропадёт и бэкап.\n\n"
                                       "Всё равно продолжить?"):
                return
        opts = {"songs": self.b_songs.get(), "skins": self.b_skins.get(),
                "extras": self.b_extras.get(), "bundle": self.b_bundle.get()}
        self._start(do_backup, osu, out, opts)

    def start_restore(self):
        raw = self.r_backup.get().strip()
        backup = resolve_backup_dir(Path(raw)) if raw else None
        osu_raw = self.r_osu.get().strip()
        if backup is None:
            return messagebox.showerror(APP_TITLE, "В выбранной папке нет бэкапа "
                                        "(ищу папки Beatmaps / Skins / Extras).")
        if not osu_raw:
            return messagebox.showerror(APP_TITLE, "Укажи папку osu!, куда восстанавливать.")
        opts = {"songs": self.r_songs.get(), "skins": self.r_skins.get(), "extras": self.r_extras.get()}
        self._start(do_restore, backup, Path(osu_raw), opts)

    def _start(self, func, *args):
        if self.worker and self.worker.is_alive():
            return
        self.cancel.clear()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._set_busy(True)
        ctx = Ctx(self.q, self.cancel, max(2, (os.cpu_count() or 4)))

        def run():
            try:
                errors = func(ctx, *args)
                self.q.put(("done", errors))
            except Exception as e:  # noqa: BLE001
                ctx.log(f"\nОШИБКА: {e}")
                self.q.put(("done", -1))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _set_busy(self, busy):
        st = "disabled" if busy else "normal"
        self.btn_backup.configure(state=st)
        self.btn_restore.configure(state=st)
        self.btn_cancel.configure(state="normal" if busy else "disabled")

    # ---------------- обновление окна ----------------

    def _poll(self):
        last_progress = None
        done = None
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", msg[1] + "\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                elif msg[0] == "progress":
                    last_progress = msg
                elif msg[0] == "done":
                    done = msg[1]
        except queue.Empty:
            pass

        if last_progress:
            _, cur, total, label = last_progress
            self.bar.configure(maximum=max(total, 1), value=cur)
            self.status.set(f"{label}: {cur} / {total}")

        if done is not None:
            self._set_busy(False)
            if self.cancel.is_set():
                self.status.set("Отменено")
            elif done == 0:
                self.status.set("Готово")
                messagebox.showinfo(APP_TITLE, "Готово!")
            else:
                self.status.set("Готово, есть ошибки")
                messagebox.showwarning(APP_TITLE, "Закончено, но были ошибки. Подробности в журнале.")

        self.after(100, self._poll)


# =====================================================================
#  Иконки (PNG в base64, вшиты в файл — отдельные картинки не нужны)
# =====================================================================

ICON_DATA = {
    "folder": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAABwUlEQVR42q2TvW5TQRSEv9ld7nUc4RgCKVAkiITgJShCxxOk"
        "BoF4BUqLlo6OCpSGJj0FDwBPAAUUSCiiSQA5zs91cr1DYcexRBLikJFWu1qt5sw5MwsXDB3u7hBZ/vvB2gZeWWEwLeGpcId0"
        "XLExNrBGRQXw7Q2NIraflokr1f64lFsz6Pdu/njz4db7sypMAIXaT25cDy+3t02zHKkypAiR4PXVuReCangvT/TnmcJhr+LT"
        "4qPumo0SQJCvVXuuu7uuD4toRKqg1J4Nz06ajQ3tWVhfnXssdV8nAEu17eTBAGlIeCgj1/hX9zRTXF9txQLCfWBImAe14qUm"
        "5eUmwscZl062VcSiCt7a6Y9n2GgtUCzdYb4qgDxl8gKhOaDpr4LekLC9eBfKBnmnQtJEw/9OnRkQUklr4TbwZaIVG6Rp4nn0"
        "1h6LCBf99S6cMI1+srDzKC6emsXO2DoiRAc0YqB7kIOOS87J48sGyhgI1ADBRjHqbd7sf1ZUzCbniTGftnLGigp5a/97SumV"
        "jWQjCfvdg5Kl4la/16c8o8D+PpTzJfzc/KF7H3r2KB7jw3/AnaHBmoihoHNO4ueWzmHmWfAHpXm1naIWV7sAAAAASUVORK5C"
        "YII="
    ),
    "osu": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAADk0lEQVR42oWVXWhcRRiGn2/mnLPZ7LpbEm1JqsRctSgRMSJq"
        "qXhVtCCEygbBVhAlCgoq1iuFNHdSvRGxYnpjVUS3seBv0QuDUH/QWCWoFyWVaDSJJa3NJpvs7jlnPi9m002bgHN15jtznpl3"
        "zjvvwCZNS2XL/zQtla2CXFm/rKCo+KKoPnGiE7V7SJPd4HpBDWJnQL5Bk8/ljcG/AVRVREQ3ABUVwb/Qx8eeQ+xBgsxWRADX"
        "Gq5AXK+g7gjRX4fk1afqOjxsZGTEXQIqKihw8It2qstlotxeGlXApcSpEqd+4sAooQUxAVEeGtXvcSsDMnpgbg1qFITScQNA"
        "ZXGMTH4v9aUGSawsNyyFtoAbuyx93ZbOXMBKHBAnSr0SE2Zvg7aTOvRR+yWVWi5bGRxMdaj8LNnCy9QqDRIXEVoY6IM7eqDQ"
        "5hWvxPDjDHwwCZUaRCYmUwxZvfiaHH3gSS2VrZf8yNEObPEsJiiQxBAYw9N3wY6tHlRPwClkQ9+frcBL47BUU8LQb7BJd8qR"
        "wSkv1RbvIZPfAqlSiw37bvKwOIUTk/DCSXj+M3h7AqoN6C7AgVshTgVNlajdkugggAfi7kZEiVPlmjzs6vXlT36D936Ci6uw"
        "XIePf/V9Vbi5G3o7oZ4I6kBl9zqg9IAT4kToLkJ76GV+PQ3FLAQGjIGOHEzMwPlVMALXbYHYCZoCem0LqNIy+Nqjw+/bmvfQ"
        "NcOCa/rSyPojIi2guFkwSmCVf5agnkI2gFu2w+JKC/bvCtywDa7O+dJsBQJRxIIyv06yOYWqEFqYr3hrAOzrgz07mqsWuPN6"
        "2N/vV3bmHEwtQCZUxIAx3wIETV98Sl1WMTZD5JTyz0JvB3QV4NHbYaAKqcK2vB++WINjE/6cGSPENTAcBzBaLlsZPTAH+gqZ"
        "nCGQhEoNDo/DDzOQOi9xDfbLPBz+EmYXIbIxUc6S1N+X10uTWipbUVQYRph+MyKTP0Um10+j2iBJQ2LnV7q96GXOVeD38x4c"
        "2ZggG5I2/sTV+uk6c6H5n0ThEHLs4RrU7iOunSZzVURghGyQ8MeFlK/OOsanHFMLKaFNiKwS5UNcPI2m98rogwsAMjLiWvHV"
        "TAvd/1aOfO5FRB4jzIbetGnTGgbEQlwD9F2Wlp+Rdx46p8NqZETcxoBdl2s6NLYTYwZQ3YWmPSCCyCwi3+H4UEbvP33lN5tH"
        "OyqbXwGXp70Oq1HVDVfAfzcFksrKoX8zAAAAAElFTkSuQmCC"
    ),
    "disk": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAABv0lEQVR42s2Uv2sUQRiGn29m9s6YM2s8tFEREW1sUikImvi/"
        "CKK1IFbL2WghKhaWFv4VghbRwkYlQVFrQRBJNLkfezG7O/NZ7J5cDJK9IOjbDAMzz3zv+30M/O+SLTtV2R1FAHSMowK7hFVK"
        "ksRsq/DKrYezdLsTgeI45vaNq2vjluXy9XvHFB6DntbgUUVqOlURq8bYT1mWX3p099qyA7Tw+c19MwfOr31bQUSqd7RG/ErQ"
        "nP2z7XZebN4H5h2AEXM4HfT8ubNzeuL4UZtleQX+s1SVKHJ8+boaXrxcEoMcBHBle7QwYuxw+MP3+qnkecEOPFTBOUuabogx"
        "YoJX/wuIqjhnWXr7gdfL72sGCATACK1WC1+UJbjxM81mo7SqNYBeCFOKDLfG7X7PRWv0QjIhnctYv7BJ601E+1UEUl405SHV"
        "iYZPleHJgvxQYOOURw2MfFUZSgR4hQKtYdhA/LyBTYXpdy6Ix4BEY13mSaM5dRGwO43LSHsGwsxTCDbQiPeSrX9/NgLKken0"
        "zuee6VtnzoSiUNUaVANiVY04yfrdj0Vr8GDbZ/NXv6/5JHELwOKEgIVq7XQ6nnoD94/1E72or6WOCM+tAAAAAElFTkSuQmCC"
    ),
    "archive": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAACEElEQVR42rWUv2sUQRTHP9+Z2du75BIDIliZgFjaqZ2NjYVY"
        "ifk3rIXAJva2Nv4HphCxtjeNNgEFBSEabUIgJpfL3u3Ms9i75HIxxgs68Iqdx/u8774fA//4CKAocMvA0M4NWyHxXxS+ftC8"
        "3fRa6kVcMpz0d8FWA1IrwH7i2f3V7ssw4C7P5u7OzzLhNZmiZNAKonuQ5oEaKOjv9S2WFRHwTMw0Z8YBQABIIhcg4dGEQENm"
        "IGgAOAAZX1oBX1UQ43GrxuyEv8KmMjmDbwDBCtyr991HvXbrx8KV9LhXkYaJ7E+dFGDEZobrdPS80fVLVuBkL/BaJG4UrVue"
        "uNYpSVLd6cwbNkaVoB9V3xvV3BRhv4qL80/iqhWEMFCiD910YTqrf0MC5+Dt54zv257ga7UxwcV24ua1Pk5gCfoVlKWbMaIO"
        "myKwjyJKA5igSrC+EdjadQRfZ00Gmw3H9YWKdl4jpNolatHht3MAZB7u3eixtSOcO5q5uWmjnRvJBrUcO+G0oqcEl2YSl+eO"
        "6ihBTKKKp0/RMaAZScKGDe5H6EWdSDZcTQkzO/4guNGPZjbY5WGckBsz6ZCpZLg8w2mE43hIMkP5Qflup8taM0Cqs9oZ+5Yy"
        "j9vu2Kd+5d8YaLluTj02ArOCsBkbV3dLyM/YuBKYnULre72vd5/SscOGHz1FOu8bOBqrE45iQvAKNqrsF13v+XnjK0EqAAAA"
        "AElFTkSuQmCC"
    ),
    "songs": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAADC0lEQVR42pWUT0zcRRTHP29mfr/dBamEFrUmHmyrRDS9YGJi"
        "NNuLHk08bDxoTQxNTUw8mHjzsHDSY4/qAe8Q49kT5aA3jH9ibWPbgy1QAVlcYGF3Zt7zQMUUC4G5vvc++c5833yFYx0TmgjX"
        "kPooAjA3QUbEjjhvUq9bqDct0Jj2B/Y1bK8mx9HXmDb/w+zak6FXnlXiCyI2IkXfi7m78d3Nqcc+bkybDwcpQ8SevdR6mlB5"
        "RWPnvIiM/Pjt2ojDnrIgNecHsBzxZRXtbtwGWP4VeSiwPoGfg6Saxsvq4CcJQTAsd7HcM42dJHHLGYK6gBm9f2fdoXcU6+Ve"
        "ytprZ9OEhBq+OiS+HAiIU+CumYL8xwmHm4II4hF/z3K8YxqvI+5nM7uOL34jdtoa23+KOH8koIgIgPfu9RtfDv2yv37+naX+"
        "7Yo8YGw4kr3S3QCTscuER05jm0vIfAvt2F9eeHAFjwRMyQUQm2+Z0gJmJAHw9ur/esMBSxrqTWNxYVUAxN+XMY0iYqMNK/0p"
        "+lurd3ZqlYqBlwOAJsxInoMM8Myl5e7u7lcAGHuf8Pf4ykTyG2/1YhysDlRvSegzzZ28D2gCYiB2bnz1NVeUL2vsLmOcNY34"
        "FANAO69cKfqHP8jb6zhx4MNJV1TRuB/YROqYX7i7MhUqgxfBkLKKpS00bqA9zaMNK3u2+m7aXk9oFMCZEZ3WgmHF3mLXm7OB"
        "SdHFhbVGURu+mHbWYtpppdxrR9NogIXS+WuQRazlXBnMLBuSAZVQOC/yxx5wc2lg9+HR5800G6iIBME8oCJOKEuYkWzmPjIs"
        "hurJ0pcnQtE3XM3b6z+lsnYFM5mbJLv502P5/h/8RuOWD0V/BQwwF/qGval+/8TjJ27RNHdz6tTX2ll/KaftzzRtfZW6mx+K"
        "3nv19ucDy7u5JbZrd9Mck6Jn3lt4MxSPfmraPQe+K45ZSfHyjanhRcyECYRJ0YcGL7shK/sji8a0f27ojTOJ3Pn9i/6F/QM0"
        "zdXBcfUqXLjA3CR5r3ZY8u4pNztWCP8DG5ODUKsn1okAAAAASUVORK5CYII="
    ),
    "skins": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAEEElEQVR42p2UW2xUVRSG/7X3PufMdNI70Av1QiWttTXBKmn0"
        "wSIiSWNEMUyLhogvICEkqMEXaTLMi+9KGk2DYIgpONUHFYiaaGOREA1WgRQpCTaGtpS2tNN2OufMOWfv5cNYw6Xy4P+2s/98"
        "e6+stX5gCSUSLPpaWeE/lIqzTMVTcqk7Wsrc3ksaAM7tZOv6fO7BIPSrSRAx+IZaKPxr0wnK3uldEphIsEgmyRzr8BpslrsN"
        "uE0zVklhCQAIjYZF+hpL+t6NzH302pFlPwNMDIBAfAuQKZEAJZNkjrdnO22h3nWUFc0GgMQMHi3+yijh4WJ6k3C5CkUA9AJY"
        "Ax8MfH3g7SQlDYOJQEwAUyoO0d5L+vgW95Pigsj2dDYAwQ9DREVL+ae0urCfwAKjXiP/dG0vZmuu6auP/yGarraIwovF3wXN"
        "gy8MojE8kASrRVjPlkxnSTSyfTKNIFKYUcaPKO0LWMIDWMKQgGM0LZSn8c3uHjVTOcnnM6f917s6N1rnGrqSJ2lHY5wlAcCx"
        "Dq/OJlzyXAe1T54UazYfouzNCpw+vB+YtbF2xXFIkcPg2Cv4/aEQp/Z9iNh0CeaWTWPDxx3BE2fXWlNF863bjhb1CwAg1jsc"
        "4Ug7NsPNmw+RE82grP43NG38DDMLFeif3IUfxt/COFWjZrgSdWeb4RUuYNX5R/DAhXoKo2Dlqj0AoPJAWh8wOAwiYv5mFcof"
        "HgDAmJuogZIMQQGYJSAY0Arrjr6Mx759GkVTpaBQSs82BNBTR7dxjI68yCURy71sK7vCzTGXlo1Rw4YU0tM1GOp7CUQEgG8f"
        "NAZkIFmrECwAAUlsdE4bsUYtj4EyAYgZcISP0XAl/jyxD2XTgIzlbochf2SwNo6RghUM6xAEBQJZEkI834M0E244RmDkPsFn"
        "2jR+2exhpNmF0gymu9crZkUla+Np1pmoFVGKJMCYAZxRQSA2wBlLEIZXkzFEEL7EcK2Clvhn/v+VsaQFL/TfE4T6MNR1uSD3"
        "pqMkQBho76XZfFMc2e27ZlfNCGGqAhxKUO0VhtRAYOWhDA5jVlRlfffw1s8L9t/yyPs98YWVEnQBAGhxwXvimYPlVmzPlVLP"
        "N5LsyrE7ymU2ESsqsqH37NBEpL+6HjRWBd14CbR8AjS5AtzeS5oYTEiAuq9DFqfdk2Ui+tyc62rfBggQBKJ8L1jHrKjM5NyO"
        "V78oSPW1snrmRwqXjK/Fv3Tv/FWVzDUdtITzhgLghQGMCQ0IhgETkbb0dTiopW4bqi8YP5AE51OGCbenTR66GEGpuLteCLnX"
        "MK+zpV2kRN4TGIA5NDkddBXPR99pa0FASTL3CFgmToAWTV9u5YpAoF4H/v3MWjjSGg2Mf7m9t2Dsrv7fS/mIZ4n/ob8B3c/w"
        "a6ZatjQAAAAASUVORK5CYII="
    ),
    "extras": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAACqUlEQVR42s1UO2sUURg935337iazibppQoiFpLEVggHJoxFW"
        "glgsWAt2QsBSZLCw9w/Y2AiTyuzGFDFsQLExZbqAkSCG3RjdR7IzO4/7WeyOjMkm0c6v+oY753Dm3DMH+IthBjGD8N8NOxAM"
        "UO2NOVOrGLcZIHahnIcR5x1uzkIQwET8kECPCeCLRJzpCwNEAO+/QlbJG59BNByE/vj4PRwyg4gGk4uTxjOD2IGAC40dCGXU"
        "XMxmqJCzYOq6cZcdCCz3ztKYCxUmU1sx17MWFphBHZ/fjy12b134yfwRlheal7/u+U1lOGvZSjjKEWRMNKEotAqGxgCTgBSS"
        "izLmL4YKcRBrP+LWsTc+YdqW5n+nm/CIHYi9G7adE/4LVdD9bogOA0MECEUAkgHuu0UECAJiCTAgCWgbGjKR5NdH0lya+NRs"
        "UmKw60JZyBrPLIOeBCHgh5CCIDjlS7JLhjQ1CF0DvC4/3zjuOqUSYmYQJRfSV8D1Vf2OLuilplKh7fVI0x5JhhyyIMKI64Hk"
        "B4ViUEnjRbIQgbkKtVAMKo02poOItywdxIBMRUlaOiiIeKvRxnShGFS4CjXBnwo2zSHadqFPlrq7fogdyyBCjzBmIAZDWgaR"
        "H2JnstTd3Xah0xyiM4Od+PmzaueDtr+rKmSHEeJcBqogoN1BpCpQopib+pB5dWSu2TgZ8j9/veXes9/0ZjIm2VEMFEZI7fj8"
        "od3B20s2qbEEZUyy/aY3k8YMJrzSU6wqNJ/LE2kKOq1jfrrpdWfHFv1i60g+UhU0cnkiVaH5NGZgyJlB7EKvlY1vR++MzcOy"
        "dj2xwu23TL2sX2utmxv1FWOfXej9Gz5N6jg9tQdr+lS9bC399rUKddBeL1tLB2v6VBp7YQ3xgBfZgfjn6u6X6Hm4M4v2F9nB"
        "QMu1wFR2AAAAAElFTkSuQmCC"
    ),
    "bundle": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAACpUlEQVR42p2Uz29VRRTHP+fMzL19pfJLwIV2UWUjL2GhAiFs"
        "WGgMdWlCgqjxT2AjJG4KK+PalWtIjMRVoZBIFAgaIZC4IK0kLqD1R+lPRB595b47c1y8Rrj4bks4y5kznznzne85UA2hR/Rc"
        "rInHuSMjyokT6cWxUx9of+PDVBSqKenDWNJOiY0h4BAMEJFEniPtpbG54Y++xEwQscfAFdjms1+/7taFCbIMlxKLZcGRoSaf"
        "DG7n8C+Xuf2wRe6UlAwQJAvExX/eXhg+9D2nTzsOHowegGazC9ZyEMnM7j8ok4r62OHO/CyXTJlemGepKMiyDDMDkxJdF0TS"
        "EABbxwXAV96fpNO9WlwCHXAZo3enODf7Bz/te4+LC9McnbjBppARzQxQsdR5kuGrimpFf8MIqnhRflyc4VbrPl4Uq5wRqQc+"
        "EU6Exc4jjgw1+XjwNQ5cu8Bf7SW25n1Es9pf1roNA4Iok+0WVxZmAMjVYWvYphaYzBhwgdG7Uxz99QZju9/h8x1v8nenwEm9"
        "M/1qt/XSMDyt4bMCn9bw3avfMb3cZtsaGvq1NJxqt/j53hxbsj6KlEi2uoq1wGjGCz7w7fQk39y5BSFnIAQa6p4P6IClWLJn"
        "4xYOvfwqAKMzv3P13iwN52srrQWKCEVKfLHjLXau38xyjAy/9ApvXB7ttt4z2cbpf5lm3cmxwWe8f/0Hdl05gxMhVyVVxK7S"
        "KxVaTB5ImCVUMIMiRb7auZcHZUmgW7VXBSyBREP8/yscHzcAZ34O71T6G17yTLP+ho5MTujNoq1/Uuqx2zc15pm6vlwlzzPJ"
        "g0Ndt43mmtZ7wJ4/+ak0GodtuVDFtBUj7dhZaT3Peu9JSJIsCMuPzs83fvuM/cdjdcD2NGJ3CqsIupJm2KqmBvgXxQ0ksf65"
        "GJkAAAAASUVORK5CYII="
    ),
    "backup": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAACtElEQVR42rWUzWucVRTGf+fc9513YpLWhCTFrix0IXajUMGV"
        "LtR2qmhXs5I4GlARhe66EZxO/wNFFy4UYxEhGxcWGVso6cKluBMXQQQXQ2YGa+PY+Xjfe46LfAxTExNBz+7e59yH8/E8F/7j"
        "kAMRRxD8xJfnHybNTlGARmu1Xr7+0y623zM9kHD96QBAHl6XqeSWTCe3zON7AFzZwfaJ5LAW3BnSzw0Ddxkclp8cYSiCiG4P"
        "x+WwdD1wfrM9wRH3+0gc4eQ2dnRCwTn7fY7gosTxvRiC8+Y2dqSWT79fye4+pHOD/jCfS8o2KGwaBxzEKR//4oW52OqF6VPz"
        "qmnea710/d5BshHqdVlcXH+A4zNfaSZPWj8OUJkRoQzg5iNgS0ohJdovEvNzm8s3O3td3deyQ4POO7d7RZ6veOF/6HS6IE55"
        "r0KRkmbJAu4lK+y1zVdutrlSn9CkTlR4pip8/EZ6Z+XGrzIqnvPctkjFwA3HEaK7G4P4YrfW/IG1aokzP04s6B9lsLR6/lnJ"
        "0htemAEmU0lqvdGrnVpzlTpKA9vPegIwf60ymyAfetBjccTb83djd+NSc7iwWlkJM9knkgj2+6DerjWvnv6mknU2s6ksGX3g"
        "QY95LN7qLn/bwhFlraqApy5ndTZbDg+WL2rwpzYuNYcA3Vrz03hv9K5tjT5q15pXATaebw6zZPjIdn52EZMLu3Ydy0bFvV8U"
        "Poyo8diJzy9sOgQkmFnxnajK0rXKM7ioQHTjcfszL6RQEUL8mw7dPJGSBAZ5ThIuo3pZdoYSdtKEhL19ukP0AUFTl5iMCauP"
        "OoAF/S2oiM5mJTdnwgcyFtbYNCBQJlHU6QLQWdrzqQC++FnlnM6kJ61vjh/yEYi4Zirej3faPz/xNY2G8X/EZBVr1cBiW/4V"
        "wzrQuF3sHv8CdQMs/As6cmQAAAAASUVORK5CYII="
    ),
    "restore": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAC2UlEQVR42rWUT2hcVRTGf+fe92YmY2q7aBdVRARFMVhQB2wJ"
        "tv5DJLgRyXPdjd3opgsXCdPX16aVQndRpBtBV/JmIW4qKIWAtdNigoKk/qmpiK4spaJt03nv3XNcTNIkzdgUoQfu4v45H989"
        "33cO/N9IzQ06lg0TzYROp588P29kmd7uebQhAxEFwprzEYQfzrZId51bImW3ZzieezpJH+TY3H2R8rCp+TBU+439Oy76I1+/"
        "aEQf6Vb/EPta5WrQ9Qzz3JMkgUMzT0h90wFRfUlhC05wN4pFm+qeMrMHGN5yP39eeR7sS3IciYT1gKk5Egk+O/261e/5GOeb"
        "EMDH/XsNQyLxq5Q9qHom6F5DvoB8gCipOTKMQ2cfc3H8LaY1fCRU1bxpeRKoRPxunG+hpeF8hOo1lfIRJndfwkwQWSX9+Y6A"
        "mDiOEtXquEgsFB9o0XzK2qPvWHt0wtAum7fVaQw3iBsRm7ZuduoTAA7O+BWGS+hMzW53FL8QDw1R9X7UyZ0jAJyYjbhcPOgs"
        "+sScu0ioFsS7C+rqF7i++CvZzj+WhenXsO+z4K181KK4SRRj5eJngHFiNmZfq+Ttk7/r9Fjrpj0HOBbgFrerWymrFKSpY26u"
        "v50e6y2xjdcZf52x58cNINBYcKFXEKJYjDHLspTU4M2nY7b/Y4w8ZyRSusNnDuBrC9orPgeuDG691ByZqEydOSW15guYQlW2"
        "dfKZqdUJ7mh3L7XhD4lqcPXyaS137YGDLLdktFZlMNykmHapyoCPDsuRc3vE9FOQyoRXkOg1etd7QB2198lEyXM/uPWWWs5l"
        "X71F895pNIC4/gIwBQ1Qa2DX/nrX2qMTyz+7+YM1gJ0kkOde02ffk+LvlzG6hEIx64sYShC+Z/HqG9YenWA896vB7mw4HP/u"
        "SVdUjyPmVWo/M/fTN3SScCuzjWN8pS4DB8h/hNzZZJ7pl+b8JaOT6GBf36X4F4BcSisBgMLjAAAAAElFTkSuQmCC"
    ),
    "cancel": (
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAACrElEQVR42rWUv08UQRTHv7MzIBTesfAPGMIbdq/dxNKD1v4K"
        "CwtjYmOjS0LsEC3lMFFLY412FiZayVkDUSvD7oHEoEGPOw7R48fOPAt29eQQ0MQpN7OfN9/3/b4H/M8zATgMSAbkcXezeww4"
        "J+WLI2DOcdUcAKh6nv7oeU9jre9k3/kA+GWxqABgUevxmuc9qxKd7SiSSYy1frFVKHDd97lKdDcDZFBOYRHRWM33uVkocET0"
        "LmUIAGKfWipl4De7zFg35nteqWsxUXm0Uklmi0U5FwRdolJJIq3DvFJTG8a0EmYI4HVbiziTI7JXLBNN5ZS6vmFMy5Wyt5Ek"
        "00NRNJa9LK/U1KYx231S9mwaMyN2di6dWVnZTWHc3h8xAYhJwMZEZVepcMOYVr+UvfUkuW2FWOuT8sGmMdv5FDa4uHghkysA"
        "Bg7EYxbASLGogoWF51dcNzeg1Lm6MckpxxntEuL8N2uTASm7myksNUKMprA/OS4yJ6vDw7c+DA/bmGgvJtpd9Ty7RPQwzWtH"
        "AoBD8iQAPr21JQDAMq8JIdI6YAcQBvgyCdj5IJAnSvNcEHQBQKR1WPN9jrXeW/U8/uR5HBPt1n2fY6LywUgdOg0MSAGYSOsw"
        "L2X5qzHb/VL21JLkEYDPA0rdqBuz7UrZk7nPgJMawgCg2qdFACYiGss7zs9oNIyZoSi6DABLRN2uUmHDmJarVLhEBPELirQt"
        "AJdKUgA21nrcVWpq09pWX1s0GHDmgqBrMIrGGkky7UrZ29gPfxhrfU8A9jfpbaP3qlkocM33eZlopn2e292PiabXfZ9rvs8R"
        "0fvO0Uv1W2vHW9bON5Pk8Xoud5EBcTN1XgA8UqmYJ4AciqJww5j7YH7rAFfbR++4LXTYChN8xGrrWGOpPOe4n7J19TcL9p/O"
        "D3uAWO/flrCIAAAAAElFTkSuQmCC"
    ),
    "app": (
        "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"
    ),
}


def main():
    try:  # чёткий шрифт на Windows с масштабированием
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
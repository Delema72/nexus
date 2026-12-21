"""Offline-consistent SQLite + media backup and restore for NEXUS.
Stop Gunicorn/Flask first. Usage: python backup.py create backup.zip
or: python backup.py restore backup.zip (requires --replace if live data exists).
"""
import argparse, os, sqlite3, shutil, tempfile, zipfile
from pathlib import Path
BASE=Path(__file__).resolve().parent
DB=Path(os.environ.get("DATABASE_PATH",BASE/"nexus.db"))
MEDIA=Path(os.environ.get("UPLOAD_DIR",BASE/"uploads"))
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("create","restore"))
    parser.add_argument("archive",type=Path)
    parser.add_argument("--replace",action="store_true",help="Replace existing database and media after validation")
    args=parser.parse_args()
    with tempfile.TemporaryDirectory() as t:
        temp=Path(t)
        if args.action=="create":
            if not DB.is_file(): parser.error("Database not found")
            with sqlite3.connect(DB) as source, sqlite3.connect(temp/"nexus.db") as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0]!="ok": parser.error("Database integrity check failed")
            with zipfile.ZipFile(args.archive,"x",zipfile.ZIP_DEFLATED) as z:
                z.write(temp/"nexus.db","nexus.db")
                for file in MEDIA.glob("*"):
                    if file.is_file() and not file.is_symlink(): z.write(file,"uploads/"+file.name)
            print("Backup created:",args.archive)
        else:
            if (DB.exists() or (MEDIA.exists() and any(MEDIA.iterdir()))) and not args.replace:
                parser.error("Existing data; create a backup, stop server and pass --replace to restore")
            with zipfile.ZipFile(args.archive) as z:
                if "nexus.db" not in z.namelist(): parser.error("Invalid backup")
                for f in z.infolist():
                    parts=Path(f.filename).parts
                    if f.filename!="nexus.db" and not(len(parts)==2 and parts[0]=="uploads" and parts[1] not in (".","..") and not f.is_dir()):
                        parser.error("Unexpected path in backup")
                    path=temp/f.filename; path.parent.mkdir(parents=True,exist_ok=True)
                    with z.open(f) as src,path.open("wb") as target: shutil.copyfileobj(src,target)
            with sqlite3.connect(temp/"nexus.db") as source:
                if source.execute("PRAGMA integrity_check").fetchone()[0]!="ok": parser.error("Database integrity check failed")
            DB.parent.mkdir(parents=True,exist_ok=True)
            staged=DB.with_name(DB.name+".restore");shutil.copy2(temp/"nexus.db",staged)
            if MEDIA.exists(): shutil.rmtree(MEDIA)
            shutil.copytree(temp/"uploads",MEDIA) if (temp/"uploads").exists() else MEDIA.mkdir(parents=True)
            os.replace(staged,DB)
            for suffix in ("-wal","-shm","-journal"): DB.with_name(DB.name+suffix).unlink(missing_ok=True)
            print("Restore complete")
if __name__=="__main__": main()

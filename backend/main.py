import json
import os
import re
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Depends, File, Form, HTTPException, UploadFile, status, Header
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import Base, SessionLocal, engine, get_db
from .models import Dish

BASE_DIR = Path(__file__).resolve().parent.parent
MODELS_DIR = BASE_DIR / "models"
DATA_JSON_PATH = BASE_DIR / "data" / "menu.json"
MAX_GLB_SIZE = 5 * 1024 * 1024  # 5 МБ

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin123")

MODELS_DIR.mkdir(parents=True, exist_ok=True)
Base.metadata.create_all(bind=engine)


def ensure_version_column():
    """Автоматически добавляет столбец version в существующую таблицу dishes (миграция старых БД)."""
    inspector = inspect(engine)
    if "dishes" in inspector.get_table_names():
        columns = {col["name"] for col in inspector.get_columns("dishes")}
        if "version" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE dishes ADD COLUMN version INTEGER NOT NULL DEFAULT 1"))


ensure_version_column()

app = FastAPI(title="AR-Menu API", version="1.2.0")


class LoginRequest(BaseModel):
    username: str
    password: str


def seed_initial_dishes():
    db = SessionLocal()
    try:
        if db.query(Dish).count() == 0 and DATA_JSON_PATH.exists():
            with open(DATA_JSON_PATH, "r", encoding="utf-8") as f:
                initial_data = json.load(f)
            for slug, item in initial_data.items():
                dish = Dish(
                    slug=slug,
                    name=item["name"],
                    calories=int(item["calories"]),
                    protein=float(item["protein"]),
                    fat=float(item["fat"]),
                    carbs=float(item["carbs"]),
                    composition=item.get("composition", ""),
                    model_whole=item.get("model_whole", item.get("model", "./dish.glb")),
                    model_cut=item.get("model_cut", item.get("model_whole", "./dish.glb")),
                    version=max(1, int(item.get("version", 1))),
                )
                db.add(dish)
            db.commit()
    finally:
        db.close()


seed_initial_dishes()


def sync_json_snapshot(db: Session):
    dishes = db.query(Dish).all()
    snapshot = {}
    for d in dishes:
        snapshot[d.slug] = {
            "name": d.name,
            "calories": d.calories,
            "protein": d.protein,
            "fat": d.fat,
            "carbs": d.carbs,
            "composition": d.composition,
            "model_whole": d.model_whole,
            "model_cut": d.model_cut or d.model_whole,
            "version": d.version,
        }
    DATA_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DATA_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)


@app.post("/api/admin/login")
def admin_login(creds: LoginRequest):
    if creds.username.strip() != ADMIN_USER or creds.password != ADMIN_PASSWORD:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
        )
    return {"status": "ok", "token": ADMIN_TOKEN}


@app.get("/api/dishes")
def get_all_dishes(db: Session = Depends(get_db)):
    dishes = db.query(Dish).all()
    return {
        d.slug: {
            "name": d.name,
            "calories": d.calories,
            "protein": d.protein,
            "fat": d.fat,
            "carbs": d.carbs,
            "composition": d.composition,
            "model_whole": d.model_whole,
            "model_cut": d.model_cut or d.model_whole,
            "version": d.version,
        }
        for d in dishes
    }


@app.get("/api/dishes/{slug}")
def get_dish(slug: str, db: Session = Depends(get_db)):
    dish = db.query(Dish).filter(Dish.slug == slug).first()
    if not dish:
        raise HTTPException(status_code=404, detail="Блюдо не найдено")
    return {
        "slug": dish.slug,
        "name": dish.name,
        "calories": dish.calories,
        "protein": dish.protein,
        "fat": dish.fat,
        "carbs": dish.carbs,
        "composition": dish.composition,
        "model_whole": dish.model_whole,
        "model_cut": dish.model_cut or dish.model_whole,
        "version": dish.version,
    }


async def read_validated_glb(upload: UploadFile) -> bytes:
    if not upload.filename or not upload.filename.lower().endswith(".glb"):
        raise HTTPException(status_code=400, detail="Допускаются только 3D-модели в формате .glb")
    content = await upload.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Загруженный файл .glb пуст")
    if len(content) > MAX_GLB_SIZE:
        raise HTTPException(status_code=400, detail="Размер файла превышает лимит 5 МБ")
    return content


def write_glb_bytes(content: bytes, filename_prefix: str) -> str:
    target_name = f"{filename_prefix}.glb"
    target_path = MODELS_DIR / target_name
    with open(target_path, "wb") as f:
        f.write(content)
    return f"./models/{target_name}"


def parse_expected_version(raw_value: Optional[str]) -> Optional[int]:
    if raw_value is None or not str(raw_value).strip():
        return None
    try:
        parsed = int(str(raw_value).strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректный номер версии карточки")
    if parsed < 1:
        raise HTTPException(status_code=400, detail="Номер версии карточки должен быть >= 1")
    return parsed


@app.post("/api/dishes")
async def create_or_update_dish(
    admin_token: str = Form(...),
    slug: str = Form(...),
    name: str = Form(...),
    calories: int = Form(...),
    protein: float = Form(...),
    fat: float = Form(...),
    carbs: float = Form(...),
    composition: str = Form(...),
    expected_version: Optional[str] = Form(None),
    file_whole: Optional[UploadFile] = File(None),
    file_cut: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    if admin_token != ADMIN_TOKEN:
        raise HTTPException(status_code=403, detail="Сессия администратора недействительна")

    slug = slug.strip()
    name = name.strip()
    composition = composition.strip()
    expected_ver = parse_expected_version(expected_version)

    if not re.match(r"^[a-z0-9_-]{2,50}$", slug):
        raise HTTPException(status_code=400, detail="Некорректный slug: допускается латиница, цифры, дефис и подчеркивание (2-50 символов)")
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Название блюда не может быть пустым")
    if calories < 0 or protein < 0 or fat < 0 or carbs < 0:
        raise HTTPException(status_code=400, detail="Показатели КБЖУ не могут быть отрицательными")
    if len(composition) < 5 or len(composition) > 600:
        raise HTTPException(status_code=400, detail="Длина состава должна составлять от 5 до 600 символов")

    has_whole_file = file_whole is not None and bool(getattr(file_whole, "filename", None) and file_whole.filename.strip())
    has_cut_file = file_cut is not None and bool(getattr(file_cut, "filename", None) and file_cut.filename.strip())

    # Предварительная проверка оптимистичной блокировки до записи файлов на диск
    existing = db.query(Dish).filter(Dish.slug == slug).first()
    if existing is None and expected_ver is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Конфликт версий: карточка «{slug}» была удалена другим администратором.",
        )
    if existing is not None:
        if expected_ver is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Блюдо с кодом «{slug}» уже существует (текущая версия: v{existing.version}). "
                    "Откройте его через кнопку «Редактировать» в каталоге, чтобы не перезаписать чужие изменения."
                ),
            )
        if existing.version != expected_ver:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Конфликт версий: карточка «{slug}» уже изменена другим администратором "
                    f"(ваша версия: v{expected_ver}, актуальная версия в БД: v{existing.version}). "
                    "Загрузите актуальную версию перед сохранением."
                ),
            )

    if existing is None and not has_whole_file:
        raise HTTPException(status_code=400, detail="Для нового блюда необходимо загрузить основную 3D-модель (.glb)")

    # Валидация загруженных .glb в памяти до изменения БД и файловой системы
    whole_bytes = await read_validated_glb(file_whole) if has_whole_file else None
    cut_bytes = await read_validated_glb(file_cut) if has_cut_file else None

    if existing is not None:
        whole_path = f"./models/{slug}.glb" if whole_bytes is not None else existing.model_whole
        if cut_bytes is not None:
            cut_path = f"./models/{slug}_cut.glb"
        elif whole_bytes is not None and (not existing.model_cut or existing.model_cut == existing.model_whole):
            cut_path = whole_path
        else:
            cut_path = existing.model_cut or whole_path

        # Атомарное обновление с проверкой версии в WHERE (Compare-And-Swap)
        updated_rows = (
            db.query(Dish)
            .filter(Dish.slug == slug, Dish.version == expected_ver)
            .update(
                {
                    Dish.name: name,
                    Dish.calories: calories,
                    Dish.protein: protein,
                    Dish.fat: fat,
                    Dish.carbs: carbs,
                    Dish.composition: composition,
                    Dish.model_whole: whole_path,
                    Dish.model_cut: cut_path,
                    Dish.version: Dish.version + 1,
                },
                synchronize_session=False,
            )
        )
        if updated_rows == 0:
            db.rollback()
            latest = db.query(Dish).filter(Dish.slug == slug).first()
            if latest is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Конфликт версий: карточка «{slug}» была удалена другим администратором.",
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Конфликт версий: карточка «{slug}» уже изменена другим администратором "
                    f"(ваша версия: v{expected_ver}, актуальная версия в БД: v{latest.version}). "
                    "Загрузите актуальную версию перед сохранением."
                ),
            )
        new_version = expected_ver + 1
    else:
        whole_path = f"./models/{slug}.glb"
        cut_path = f"./models/{slug}_cut.glb" if cut_bytes is not None else whole_path
        new_dish = Dish(
            slug=slug,
            name=name,
            calories=calories,
            protein=protein,
            fat=fat,
            carbs=carbs,
            composition=composition,
            model_whole=whole_path,
            model_cut=cut_path,
            version=1,
        )
        db.add(new_dish)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Конфликт: блюдо с кодом «{slug}» только что было создано другим администратором.",
            )
        new_version = 1

    try:
        if whole_bytes is not None:
            write_glb_bytes(whole_bytes, slug)
        if cut_bytes is not None:
            write_glb_bytes(cut_bytes, f"{slug}_cut")
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка сохранения данных: {exc}")

    sync_json_snapshot(db)

    return {
        "status": "ok",
        "slug": slug,
        "name": name,
        "version": new_version,
        "model_whole": whole_path,
        "model_cut": cut_path,
    }


@app.delete("/api/dishes/{slug}")
def delete_dish(slug: str, authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    if authorization != f"Bearer {ADMIN_TOKEN}":
        raise HTTPException(status_code=403, detail="Отказ в доступе")

    dish = db.query(Dish).filter(Dish.slug == slug).first()
    if not dish:
        raise HTTPException(status_code=404, detail="Блюдо не найдено")

    # Физическое удаление файлов с диска
    for file_path in [dish.model_whole, dish.model_cut]:
        if file_path and file_path.startswith("./models/"):
            full_path = MODELS_DIR / file_path.replace("./models/", "")
            if full_path.exists():
                try:
                    full_path.unlink()
                except Exception:
                    pass

    db.delete(dish)
    db.commit()
    sync_json_snapshot(db)

    return {"status": "ok", "detail": f"Блюдо {slug} удалено"}


@app.get("/")
def serve_index():
    return FileResponse(BASE_DIR / "index.html")


@app.get("/admin")
def serve_admin():
    return FileResponse(BASE_DIR / "admin.html")


@app.get("/dish.glb")
def serve_root_dish():
    return FileResponse(BASE_DIR / "dish.glb")


app.mount("/css", StaticFiles(directory=BASE_DIR / "css"), name="css")
app.mount("/js", StaticFiles(directory=BASE_DIR / "js"), name="js")
app.mount("/data", StaticFiles(directory=BASE_DIR / "data"), name="data")
app.mount("/models", StaticFiles(directory=MODELS_DIR), name="models")
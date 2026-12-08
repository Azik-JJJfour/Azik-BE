from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query

from app.db import get_db, init_schema, today

MealType = Literal["simple", "breakfast", "lunch", "dinner"]


@asynccontextmanager
async def lifespan(app):
    init_schema()
    yield


app = FastAPI(title="J4 API", lifespan=lifespan)


@app.get("/api/cafeterias")
def list_cafeterias(db=Depends(get_db)):
    rows = db.execute(
        "SELECT id, name, menu_fixed, meal_types, close_time, open_weekdays FROM cafeterias ORDER BY id"
    ).fetchall()
    for r in rows:
        r["close_time"] = r["close_time"].strftime("%H:%M")
    return rows


@app.get("/api/menus")
def get_menus(
    day: date | None = Query(None, alias="date"),
    start: date | None = Query(None, alias="from"),
    end: date | None = Query(None, alias="to"),
    cafeteria_id: int | None = None,
    meal_type: MealType | None = None,
    db=Depends(get_db),
):
    if start or end:
        if day or not (start and end):
            raise HTTPException(400, "기간은 from과 to를 함께 써야 하고, date와 같이 쓸 수 없습니다.")
        if not 0 <= (end - start).days < 14:
            raise HTTPException(400, "기간은 from ≤ to, 최대 14일입니다.")
    else:
        start = end = day or today()

    p = {"start": start, "end": end, "cid": cafeteria_id, "meal": meal_type}
    cafeterias = db.execute(
        "SELECT id, name, meal_types, open_weekdays FROM cafeterias WHERE %(cid)s::int IS NULL OR id = %(cid)s ORDER BY id", p
    ).fetchall()
    # date가 NULL인 행 = 고정 메뉴/사진. 운영 요일이면 어느 날짜든 붙는다
    items = db.execute(
        """SELECT id, cafeteria_id, date, meal_type, name FROM menu_items
           WHERE (date BETWEEN %(start)s AND %(end)s OR date IS NULL)
             AND (%(cid)s::int IS NULL OR cafeteria_id = %(cid)s)
             AND (%(meal)s::text IS NULL OR meal_type = %(meal)s)
           ORDER BY sort_order, id""", p
    ).fetchall()
    sold_outs = {
        (r["menu_item_id"], r["date"]): {"at": r["created_at"], "substitute": r["substitute"]}
        for r in db.execute("SELECT * FROM sold_outs WHERE date BETWEEN %(start)s AND %(end)s", p)
    }
    photos = {
        (r["cafeteria_id"], r["date"], r["meal_type"]): r["image_url"]
        for r in db.execute(
            "SELECT cafeteria_id, date, meal_type, image_url FROM food_photos WHERE date BETWEEN %(start)s AND %(end)s OR date IS NULL", p
        )
    }

    days = []
    d = start
    while d <= end:
        out = []
        for c in cafeterias:
            open_today = d.isoweekday() in c["open_weekdays"]
            meals = []
            for mt in c["meal_types"]:
                if meal_type and mt != meal_type:
                    continue
                mine = [i for i in items if i["cafeteria_id"] == c["id"] and i["meal_type"] == mt]
                todays = [i for i in mine if i["date"] == d]
                if open_today:
                    todays += [i for i in mine if i["date"] is None]
                photo = photos.get((c["id"], d, mt)) or (photos.get((c["id"], None, mt)) if open_today else None)
                if todays or photo:
                    meals.append({
                        "meal_type": mt,
                        "photo_url": photo,
                        "items": [{"id": i["id"], "name": i["name"], "sold_out": sold_outs.get((i["id"], d))} for i in todays],
                    })
            out.append({"id": c["id"], "name": c["name"], "meals": meals})
        days.append({"date": d, "cafeterias": out})
        d += timedelta(days=1)
    return {"days": days}

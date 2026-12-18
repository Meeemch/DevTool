from typing import Annotated

from fastapi import Body, FastAPI, HTTPException
from sqlalchemy import insert, select
from sqlalchemy.exc import SQLAlchemyError

from setup_db import engine, tasks


app = FastAPI(title="DevTool Tasks")


@app.get("/healthz")
def health():
    try:
        with engine.connect() as connection:
            connection.execute(select(tasks.c.id).limit(1))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok"}


@app.get("/tasks")
def list_tasks():
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(tasks).order_by(tasks.c.id)).mappings()]


@app.post("/tasks", status_code=201)
def create_task(title: Annotated[str, Body(embed=True, min_length=1, max_length=120)]):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="Title must contain a non-space character")
    with engine.begin() as connection:
        result = connection.execute(insert(tasks).values(title=title))
        return {"id": result.inserted_primary_key[0], "title": title}

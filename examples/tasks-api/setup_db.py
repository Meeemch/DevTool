from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine


engine = create_engine("sqlite:///tasks.sqlite3")
metadata = MetaData()
tasks = Table(
    "tasks",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("title", String(120), nullable=False),
)


if __name__ == "__main__":
    metadata.create_all(engine)
    print("Tasks database is ready.")

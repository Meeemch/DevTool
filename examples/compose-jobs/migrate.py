from storage import database


def main():
    with database() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id uuid PRIMARY KEY,
                input text NOT NULL,
                result text
            )
        """)
    print("Миграция выполнена.")


if __name__ == "__main__":
    main()

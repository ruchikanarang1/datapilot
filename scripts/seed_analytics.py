import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings


async def seed_database():

    engine = create_async_engine(
        settings.ANALYTICS_DATABASE_URL
    )

    async with engine.begin() as connection:

        await connection.execute(text("""
            CREATE TABLE customers (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100),
                email VARCHAR(255),
                city VARCHAR(100)
            )
        """))

        await connection.execute(text("""
            CREATE TABLE products (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100),
                category VARCHAR(100),
                price NUMERIC(10,2)
            )
        """))

        await connection.execute(text("""
            CREATE TABLE orders (
                id SERIAL PRIMARY KEY,
                customer_id INTEGER REFERENCES customers(id),
                total_amount NUMERIC(10,2),
                status VARCHAR(30),
                order_date TIMESTAMP
            )
        """))

        await connection.execute(text("""
            CREATE TABLE order_items (
                id SERIAL PRIMARY KEY,
                order_id INTEGER REFERENCES orders(id),
                product_id INTEGER REFERENCES products(id),
                quantity INTEGER,
                unit_price NUMERIC(10,2)
            )
        """))

        await connection.execute(text("""
            INSERT INTO customers (name, email, city)
            VALUES
                ('Alice', 'alice@example.com', 'Hyderabad'),
                ('Bob', 'bob@example.com', 'Bangalore'),
                ('Charlie', 'charlie@example.com', 'Mumbai')
        """))

        await connection.execute(text("""
            INSERT INTO products (name, category, price)
            VALUES
                ('Laptop', 'Electronics', 60000),
                ('Phone', 'Electronics', 30000),
                ('Chair', 'Furniture', 5000),
                ('Desk', 'Furniture', 12000)
        """))

        await connection.execute(text("""
            INSERT INTO orders
                (customer_id, total_amount, status, order_date)
            VALUES
                (1, 65000, 'completed', '2026-10-05'),
                (2, 30000, 'completed', '2026-10-12'),
                (3, 17000, 'completed', '2026-10-18'),
                (1, 12000, 'pending', '2026-10-25')
        """))

        await connection.execute(text("""
            INSERT INTO order_items
                (order_id, product_id, quantity, unit_price)
            VALUES
                (1, 1, 1, 60000),
                (1, 4, 1, 5000),
                (2, 2, 1, 30000),
                (3, 3, 1, 5000),
                (3, 4, 1, 12000),
                (4, 4, 1, 12000)
        """))

    await engine.dispose()

    print("Analytics database seeded successfully!")


if __name__ == "__main__":
    asyncio.run(seed_database())
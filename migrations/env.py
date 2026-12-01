from alembic import context
from sqlalchemy import create_engine, pool

from product_graph.storage import Base

database = context.get_x_argument(as_dictionary=True).get(
    "database", context.config.get_main_option("sqlalchemy.url")
)

if context.is_offline_mode():
    context.configure(url=database, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(database, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()

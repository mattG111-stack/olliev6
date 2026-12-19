"""Retain explicitly requested development checks independently of weekly imports."""
from alembic import op
from sqlalchemy import inspect
from models import DevelopmentCheck
revision = 'e0f1a2b3c4d5'
down_revision = 'd9e0f1a2b3c4'
branch_labels = None
depends_on = None


def upgrade():
    if 'development_checks' not in inspect(op.get_bind()).get_table_names():
        DevelopmentCheck.__table__.create(op.get_bind())


def downgrade():
    op.drop_table('development_checks')

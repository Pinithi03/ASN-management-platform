"""users.company_id nullable

Admins are not tied to a single plant, so users.company_id must allow NULL
(the model has always said so). Migration afae7ae87998 was meant to do this
but its upgrade() was empty, so fresh databases (e.g. the first production
deploy) kept NOT NULL and the first admin login failed with a 500 on
/auth/me. Safe to run where the column is already nullable.

Revision ID: b5e8f1c3d2a7
Revises: a7c4e2d91f30
Create Date: 2026-12-07 11:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b5e8f1c3d2a7'
down_revision: Union[str, None] = 'a7c4e2d91f30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('users', 'company_id', existing_type=sa.UUID(), nullable=True)


def downgrade() -> None:
    # Fails if any admin rows have no company — those must be fixed first.
    op.alter_column('users', 'company_id', existing_type=sa.UUID(), nullable=False)

"""booking changes: calls to cancel or move a confirmed booking

Revision ID: 7c2e9a51d0b4
Revises: 4d6ba3123d48
"""

import sqlalchemy as sa
from alembic import op

revision = '7c2e9a51d0b4'
down_revision = '4d6ba3123d48'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('bookings', sa.Column('kind', sa.Text(), server_default='book', nullable=False))
    op.add_column('bookings', sa.Column('original_booking_id', sa.BigInteger(), nullable=True))
    op.create_check_constraint('booking_kind', 'bookings', "kind IN ('book', 'cancel', 'reschedule')")
    op.create_foreign_key('bookings_original_booking_id_fkey', 'bookings', 'bookings',
                          ['original_booking_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('bookings_original_booking_id_fkey', 'bookings', type_='foreignkey')
    op.drop_constraint('booking_kind', 'bookings', type_='check')
    op.drop_column('bookings', 'original_booking_id')
    op.drop_column('bookings', 'kind')

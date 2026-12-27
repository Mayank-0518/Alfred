"""general calls: any service, inquiries, offered alternatives and reference codes

Revision ID: b5d0e3f7a912
Revises: 7c2e9a51d0b4
"""

import sqlalchemy as sa
from alembic import op

revision = 'b5d0e3f7a912'
down_revision = '7c2e9a51d0b4'
branch_labels = None
depends_on = None

OLD_STATES = ("'proposed', 'approved', 'calling', 'confirmed', 'declined', 'unclear', 'not_reached', "
              "'not_called', 'cancelled', 'expired'")


def upgrade() -> None:
    op.drop_constraint('booking_kind', 'bookings', type_='check')
    op.create_check_constraint('booking_kind', 'bookings', "kind IN ('book', 'cancel', 'reschedule', 'inquire')")
    op.drop_constraint('booking_state', 'bookings', type_='check')
    op.create_check_constraint('booking_state', 'bookings', f"state IN ({OLD_STATES}, 'alternative', 'answered')")
    op.alter_column('bookings', 'party_size', existing_type=sa.Integer(), nullable=True)
    for name, type_ in (('service', sa.Text()), ('question', sa.Text()), ('answer', sa.Text()),
                        ('reference', sa.Text()), ('offered_date', sa.Date()), ('offered_time', sa.Time()),
                        ('callback_of_id', sa.BigInteger())):
        op.add_column('bookings', sa.Column(name, type_, nullable=True))
    op.create_foreign_key('bookings_callback_of_id_fkey', 'bookings', 'bookings',
                          ['callback_of_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.execute("DELETE FROM bookings WHERE kind = 'inquire'")
    op.execute("UPDATE bookings SET state = 'declined' WHERE state = 'alternative'")
    op.execute("UPDATE bookings SET party_size = 1 WHERE party_size IS NULL")
    op.drop_constraint('bookings_callback_of_id_fkey', 'bookings', type_='foreignkey')
    for name in ('callback_of_id', 'offered_time', 'offered_date', 'reference', 'answer', 'question', 'service'):
        op.drop_column('bookings', name)
    op.alter_column('bookings', 'party_size', existing_type=sa.Integer(), nullable=False)
    op.drop_constraint('booking_state', 'bookings', type_='check')
    op.create_check_constraint('booking_state', 'bookings', f"state IN ({OLD_STATES})")
    op.drop_constraint('booking_kind', 'bookings', type_='check')
    op.create_check_constraint('booking_kind', 'bookings', "kind IN ('book', 'cancel', 'reschedule')")

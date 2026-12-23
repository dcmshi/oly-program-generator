"""coach_labels outlive the accounts they came from (FEAT-17).

Deleting an account cascaded into its grades twice: the grader's own went with
the grader, and every coach's grades of its programs went with the programs.
All three references are now nullable and ON DELETE SET NULL, like `llm_spend`.

`compared` says what was graded once the program rows are gone:
{"a": {"phase", "duration_weeks", "model"}, "b": {...}}, written with the grade
(`web/queries/labels.save_label`) and filled here for the existing ones. It
holds no program name, because a name can contain the athlete's.

Deleting a single program still deletes its grades, now by an explicit
statement (`shared/program_sql.DELETE_GRADES`) instead of the cascade.

The downgrade DELETES every grade that has lost its grader or a program: the
old columns are NOT NULL, and nothing says whose it was. It also drops
`compared`.

Revision ID: 0034_keep_grades
Revises: 0033_max_history_meets
Create Date: 2026-12-22
"""
from alembic import op

revision = "0034_keep_grades"
down_revision = "0033_max_history_meets"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE coach_labels
            ALTER COLUMN coach_account_id DROP NOT NULL,
            ALTER COLUMN program_a_id DROP NOT NULL,
            ALTER COLUMN program_b_id DROP NOT NULL,
            DROP CONSTRAINT coach_labels_coach_account_id_fkey,
            DROP CONSTRAINT coach_labels_program_a_id_fkey,
            DROP CONSTRAINT coach_labels_program_b_id_fkey,
            ADD CONSTRAINT coach_labels_coach_account_id_fkey
                FOREIGN KEY (coach_account_id) REFERENCES athletes(id) ON DELETE SET NULL,
            ADD CONSTRAINT coach_labels_program_a_id_fkey
                FOREIGN KEY (program_a_id) REFERENCES generated_programs(id) ON DELETE SET NULL,
            ADD CONSTRAINT coach_labels_program_b_id_fkey
                FOREIGN KEY (program_b_id) REFERENCES generated_programs(id) ON DELETE SET NULL,
            ADD COLUMN compared JSONB NOT NULL DEFAULT '{}'::jsonb
    """)
    op.execute("""
        UPDATE coach_labels cl SET compared = jsonb_build_object(
            'a', jsonb_build_object('phase', pa.phase, 'duration_weeks', pa.duration_weeks,
                                    'model', pa.generation_params->>'model'),
            'b', jsonb_build_object('phase', pb.phase, 'duration_weeks', pb.duration_weeks,
                                    'model', pb.generation_params->>'model'))
        FROM generated_programs pa, generated_programs pb
        WHERE pa.id = cl.program_a_id AND pb.id = cl.program_b_id
    """)


def downgrade():
    op.execute("DELETE FROM coach_labels "
               "WHERE coach_account_id IS NULL OR program_a_id IS NULL OR program_b_id IS NULL")
    op.execute("""
        ALTER TABLE coach_labels
            DROP COLUMN compared,
            DROP CONSTRAINT coach_labels_coach_account_id_fkey,
            DROP CONSTRAINT coach_labels_program_a_id_fkey,
            DROP CONSTRAINT coach_labels_program_b_id_fkey,
            ALTER COLUMN coach_account_id SET NOT NULL,
            ALTER COLUMN program_a_id SET NOT NULL,
            ALTER COLUMN program_b_id SET NOT NULL,
            ADD CONSTRAINT coach_labels_coach_account_id_fkey
                FOREIGN KEY (coach_account_id) REFERENCES athletes(id) ON DELETE CASCADE,
            ADD CONSTRAINT coach_labels_program_a_id_fkey
                FOREIGN KEY (program_a_id) REFERENCES generated_programs(id) ON DELETE CASCADE,
            ADD CONSTRAINT coach_labels_program_b_id_fkey
                FOREIGN KEY (program_b_id) REFERENCES generated_programs(id) ON DELETE CASCADE
    """)

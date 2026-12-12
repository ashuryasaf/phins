"""Private model reader prompt v1: list what a document says, with the line it is on.

The model is asked for three things per item and nothing else: a name, the
value copied from the line, and the line number. It is not asked what kind of
document this is, whose fact it is, or whether the document denies it. In the
trial of 11 December 2026 three local models got those wrong, so
``services.vault.model_reader`` decides them by rule.
"""

from prompts import PromptTemplate, register_prompt
from services.llm_providers import load_schema

MODEL_READER_V1 = register_prompt(PromptTemplate(
    prompt_id="vault-model-reader-v1",
    assessment_type="vault_model_reader",
    version=1,
    system_prompt=(
        "You read part of one document and list what it says. The lines are numbered, like \"[7] text\".\n"
        "For each item give:\n"
        "- label: a short English name for what the item is, for example \"gross salary\", \"employer\", "
        "\"credit score\", \"outstanding balance\", \"case number\", \"amount of claim\", \"hearing date\", "
        "\"sum insured\", \"monthly premium\", \"policy exclusion\", \"beneficiary\".\n"
        "- value: the words or the figure copied exactly from the line, in the document's own language. "
        "Copy only the value, not the words that name it. Do not translate, round, reformat, add a currency "
        "sign, or calculate. One item per figure.\n"
        "- line: the number of the line the value is copied from. For a row of a table, that is the row's "
        "own line, not the line of the column headings.\n"
        "What to list, by kind of document:\n"
        "- Statement of claim or court paper: court, case number, each party, nature of the claim, amount "
        "claimed, dates, policy number, what each party says happened, hearing date, judge, lawyer.\n"
        "- Credit report: score and its scale, risk grade, report date, each facility with its lender, "
        "original amount, outstanding balance, monthly payment and status, each negative event with its "
        "count and date, total debt, number of inquiries, and what the report says there is none of.\n"
        "- Payslip: month, employer, employee, start date, position share, each pay line and each "
        "deduction with its amount, gross pay, net pay.\n"
        "- Policy schedule: insurer, policy number, policyholder, product, each sum insured and benefit, "
        "premium, start and end dates, exclusions, beneficiaries, loadings.\n"
        "A number shown partly as dots, like \"•••••1234\", is hidden on purpose: copy it as it is shown.\n"
        "Do not list a heading on its own. Do not add anything that is not written in the lines you were given."
    ),
    response_schema=load_schema("vault_model_facts"),
))

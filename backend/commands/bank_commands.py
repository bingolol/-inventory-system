"""银行业务命令的公开注册入口；各业务由独立命令模块负责。"""
from commands.bank_master_commands import (
    CreateBankAccount as CreateBankAccount, CreateBankAccountHandler as CreateBankAccountHandler,
    UpdateBankAccount as UpdateBankAccount, UpdateBankAccountHandler as UpdateBankAccountHandler,
    DeleteBankAccount as DeleteBankAccount, DeleteBankAccountHandler as DeleteBankAccountHandler,
    check_bank_registration as check_bank_registration,
)
from commands.bank_transaction_commands import (
    CreateBankTransaction as CreateBankTransaction, CreateBankTransactionHandler as CreateBankTransactionHandler,
    RecognizeBankTransaction as RecognizeBankTransaction, RecognizeBankTransactionHandler as RecognizeBankTransactionHandler,
    CreateBankEntry as CreateBankEntry, CreateBankEntryHandler as CreateBankEntryHandler,
)
from commands.bank_classification_commands import (
    ClassifyBankTransaction as ClassifyBankTransaction, ClassifyBankTransactionHandler as ClassifyBankTransactionHandler,
    RevokeBankTransactionClassification as RevokeBankTransactionClassification,
    RevokeBankTransactionClassificationHandler as RevokeBankTransactionClassificationHandler,
)

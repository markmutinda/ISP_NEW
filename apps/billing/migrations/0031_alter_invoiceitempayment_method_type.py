from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('billing', '0030_azampay_configuration')]

    operations = [
        migrations.AlterField(
            model_name='invoiceitempayment',
            name='method_type',
            field=models.CharField(
                max_length=20,
                choices=[
                    ('AZAMPAY_MOMO', 'AzamPay Mobile Money (TZ)'),
                    ('IOTEC_MOMO', 'iotec Mobile Money (UG)'),
                    ('MPESA_STK', 'M-Pesa STK Push'),
                    ('MPESA_TILL', 'M-Pesa Till'),
                    ('MPESA_PAYBILL', 'M-Pesa Paybill'),
                    ('BANK_TRANSFER', 'Bank Transfer'),
                    ('PAYMENT_LINK', 'Payment Link'),
                    ('CASH', 'Cash'),
                    ('CHEQUE', 'Cheque'),
                    ('CREDIT_CARD', 'Credit Card'),
                    ('DEBIT_CARD', 'Debit Card'),
                    ('MOBILE_MONEY', 'Mobile Money'),
                    ('VOUCHER', 'Voucher'),
                    ('OTHER', 'Other'),
                ],
            ),
        ),
    ]

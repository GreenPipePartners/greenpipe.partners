from django.db import migrations


GIST_ID = "aac096af04e65b741af32a3590d6cbd3"


def update_recipient(apps, schema_editor):
    Report = apps.get_model("portal", "Report")
    Report.objects.filter(customer="Hanwha", gist_id=GIST_ID).update(customer_name="Chris Godfrey")


def restore_recipients(apps, schema_editor):
    Report = apps.get_model("portal", "Report")
    Report.objects.filter(customer="Hanwha", gist_id=GIST_ID).update(
        customer_name="Chris Godfrey, Jermyn Chester, and Edward Wingrove"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0022_add_hanwha_weekly_report_20261207"),
    ]

    operations = [
        migrations.RunPython(update_recipient, restore_recipients),
    ]

from django.db import migrations


GIST_ID = "d5b35771a8b0d35eec817eb1c01f5d5f"


def add_report(apps, schema_editor):
    Report = apps.get_model("portal", "Report")
    Report.objects.update_or_create(
        customer="Hanwha",
        gist_id=GIST_ID,
        defaults={
            "customer_name": "Jermyn Chester",
            "report_type": "engineering",
            "title": "Houston Furnace Monitoring Proposal",
            "gist_url": f"https://gist.github.com/Bobby-Miller/{GIST_ID}",
        },
    )


def remove_report(apps, schema_editor):
    Report = apps.get_model("portal", "Report")
    Report.objects.filter(customer="Hanwha", gist_id=GIST_ID).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0023_update_hanwha_weekly_recipient_20261207"),
    ]

    operations = [
        migrations.RunPython(add_report, remove_report),
    ]

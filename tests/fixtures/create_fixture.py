"""
Generates a realistic fake OVH invoice PDF for testing.
Run: python tests/fixtures/create_fixture.py
Requires: pip install reportlab
"""

from pathlib import Path


def create_fake_invoice(output_path: Path) -> None:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.pdfgen import canvas
    except ImportError:
        # Fallback: create minimal valid PDF without reportlab
        _create_minimal_pdf(output_path)
        return

    c = canvas.Canvas(str(output_path), pagesize=A4)
    width, height = A4

    c.setFont("Helvetica-Bold", 20)
    c.drawString(20 * mm, height - 30 * mm, "OVHcloud")

    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, height - 45 * mm, "2 Rue Kellermann, 59100 Roubaix")
    c.drawString(20 * mm, height - 50 * mm, "SIRET: 42476141900045 — TVA: FR22424761419")

    c.setFont("Helvetica-Bold", 14)
    c.drawString(20 * mm, height - 70 * mm, "FACTURE")

    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, height - 80 * mm, "Numero: FR20240115-00001")
    c.drawString(20 * mm, height - 86 * mm, "Date: 15/01/2024")
    c.drawString(20 * mm, height - 92 * mm, "Echeance: 15/02/2024")

    c.setFont("Helvetica-Bold", 11)
    c.drawString(20 * mm, height - 110 * mm, "Facture a:")
    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, height - 116 * mm, "Acme Corp")
    c.drawString(20 * mm, height - 122 * mm, "John Doe")
    c.drawString(20 * mm, height - 128 * mm, "SIREN: 123456789")

    c.setFont("Helvetica-Bold", 10)
    c.drawString(20 * mm, height - 150 * mm, "Description")
    c.drawString(100 * mm, height - 150 * mm, "HT")
    c.drawString(130 * mm, height - 150 * mm, "TVA 20%")
    c.drawString(160 * mm, height - 150 * mm, "TTC")

    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, height - 158 * mm, "VPS SSD 2 — Hebergement mensuel")
    c.drawString(100 * mm, height - 158 * mm, "3,99 EUR")
    c.drawString(130 * mm, height - 158 * mm, "0,80 EUR")
    c.drawString(160 * mm, height - 158 * mm, "4,79 EUR")

    c.setFont("Helvetica-Bold", 11)
    c.drawString(100 * mm, height - 170 * mm, f"Total HT: 3,99 EUR")
    c.drawString(100 * mm, height - 177 * mm, f"Total TVA: 0,80 EUR")
    c.drawString(100 * mm, height - 184 * mm, f"Total TTC: 4,79 EUR")

    c.save()
    print(f"Fixture created: {output_path}")


def _create_minimal_pdf(output_path: Path) -> None:
    """Minimal valid PDF without external deps."""
    content = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj
4 0 obj<</Length 200>>
stream
BT
/F1 12 Tf
50 700 Td
(FACTURE - OVHcloud) Tj
0 -20 Td
(Facture a: Acme Corp) Tj
0 -20 Td
(SIREN: 123456789) Tj
0 -20 Td
(Montant HT: 3.99 EUR) Tj
0 -20 Td
(TVA 20%: 0.80 EUR) Tj
0 -20 Td
(Montant TTC: 4.79 EUR) Tj
ET
endstream
endobj
5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj
xref
0 6
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000274 00000 n
0000000525 00000 n
trailer<</Size 6/Root 1 0 R>>
startxref
610
%%EOF"""
    output_path.write_bytes(content)
    print(f"Minimal fixture created: {output_path}")


if __name__ == "__main__":
    out = Path(__file__).parent / "facture_ovh_exemple.pdf"
    create_fake_invoice(out)

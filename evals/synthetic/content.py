"""What the synthetic invoices say: fictional parties, products, and amounts that add up.

The arithmetic here is written separately from `invoice_guardrails.checks` on purpose. An invoice
built with the code that later checks it would prove nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from random import Random

from invoice_guardrails.models import (
    AuthorizationType,
    DocumentType,
    Invoice,
    Issuer,
    LineItem,
    OtherTax,
    Recipient,
    VatLine,
    VatStatus,
)

# The day the invoices are checked on. Fixed, so an answer doesn't change with the calendar.
TODAY = date(2026, 12, 15)

ZERO = Decimal(0)


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


# --- fictional parties -------------------------------------------------------------------------


def cuit(prefix: int, serial: int) -> str:
    """A CUIT with a valid check digit, numbered next to ARCA's own example, 30-00000000-7.

    A random one could belong to somebody.
    """
    body = f"{prefix}{serial:08d}"
    remainder = sum(int(d) * w for d, w in zip(body, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2), strict=True))
    digit = (11 - remainder % 11) % 11
    if digit == 10:
        raise ValueError(f"no check digit exists for {body}")
    return f"{body}{digit}"


@dataclass(frozen=True)
class Company:
    name: str
    cuit: str
    address: str


REGISTERED = (
    Company("Ferretería Ficticia SA", cuit(30, 11), "Calle Inventada 123, Ciudad Ejemplo"),
    Company("Alimentos Imaginarios SRL", cuit(30, 12), "Av. Inexistente 4500, Villa Muestra"),
    Company("Distribuidora Quimera SA", cuit(30, 13), "Ruta Ficticia Km 12, Pueblo Modelo"),
    Company("Electro Fantasía SRL", cuit(30, 14), "Pasaje Supuesto 87, Ciudad Ejemplo"),
)
BUYERS = (
    Company("Comprador Inventado SRL", cuit(30, 22), "Bv. Hipotético 900, Villa Muestra"),
    Company("Almacén Utopía SA", cuit(30, 23), "Calle Irreal 55, Ciudad Ejemplo"),
    Company("Construcciones Espejismo SA", cuit(30, 24), "Av. Aparente 2100, Pueblo Modelo"),
)
SMALL = (
    Company("Diseños Imaginarios de A. Ejemplo", cuit(20, 31), "Calle Simulada 8, Villa Muestra"),
    Company("Taller Ilusión de B. Muestra", cuit(20, 33), "Calle Postiza 310, Ciudad Ejemplo"),
)
EXEMPT_BUYERS = (
    Company("Asociación Civil Quimera", cuit(30, 41), "Plaza Ideal 1, Pueblo Modelo"),
    Company("Biblioteca Popular Ficción", cuit(30, 43), "Calle Novela 77, Villa Muestra"),
)

# Printed on every real invoice and not in the schema: numbers and dates that are easy to take for
# the ones that matter.
STARTED = ("01/03/2010", "15/08/2004", "01/11/2017", "20/05/1999")


# --- products: description, lowest and highest price, VAT rate ------------------------------------

HARDWARE = (
    ("Taladro percutor 13 mm", 85000, 140000, "21"),
    ("Caja de tornillos x 100", 2500, 6800, "21"),
    ("Juego de llaves combinadas", 31000, 58000, "21"),
    ("Cinta métrica 5 m", 3900, 9200, "21"),
    ("Disco de corte 115 mm", 1100, 2900, "21"),
    ("Pintura látex interior 20 L", 48000, 91000, "21"),
    ("Rodillo antigota 22 cm", 4100, 9900, "21"),
    ("Cable unipolar 2,5 mm x 100 m", 52000, 88000, "21"),
    ("Llave térmica 2x20 A", 9800, 19500, "21"),
    ("Guantes de trabajo (par)", 1800, 5200, "21"),
)
FOOD = (
    ("Carne vacuna, corte delantero (kg)", 6500, 9800, "10.5"),
    ("Harina 000 x 25 kg", 14000, 21000, "10.5"),
    ("Aceite de girasol 5 L", 9000, 15500, "21"),
    ("Yerba mate 1 kg", 3200, 5900, "21"),
    ("Tomate redondo (kg)", 900, 2300, "10.5"),
    ("Galletitas surtidas x 12", 8800, 14200, "21"),
)
EQUIPMENT = (
    ("Router industrial", 350, 900, "21"),
    ("Sensor de temperatura", 40, 120, "21"),
    ("Fuente de alimentación 24 V", 60, 180, "21"),
)
SERVICES = (
    ("Diseño de catálogo", 250000, 480000, "0"),
    ("Mantenimiento mensual del sitio web", 180000, 320000, "0"),
    ("Sesión de fotos de productos", 90000, 210000, "0"),
)


def _price(rng: Random, low: int, high: int) -> Decimal:
    return Decimal(rng.randrange(low * 100, high * 100)) / 100


def _line(
    product: tuple,
    quantity: Decimal,
    price: Decimal,
    *,
    rate: Decimal | None = None,
    discount: Decimal = ZERO,
) -> LineItem:
    return LineItem(
        description=product[0],
        quantity=quantity,
        unit_price=price,
        discount=discount,
        vat_rate=rate,
        amount=cents(quantity * price - discount),
    )


# --- one builder per letter ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Head:
    """The part every invoice has: who, when, and the authorization."""

    issuer: Company
    buyer: Company | None
    fields: dict


def _head(rng: Random, number: int, sellers: tuple, buyers: tuple | None) -> _Head:
    issued = TODAY - timedelta(days=rng.randrange(0, 12))
    fields = {
        "point_of_sale": rng.randrange(1, 40),
        "number": number,
        "issue_date": issued,
        "currency": "PES",
        "authorization_type": AuthorizationType.CAE,
        # 14 digits like a real CAE, and plainly made up.
        "authorization_code": f"99999{rng.randrange(10**9):09d}",
        "authorization_expiry": issued + timedelta(days=10),
    }
    return _Head(rng.choice(sellers), rng.choice(buyers) if buyers else None, fields)


def _recipient(company: Company, status: VatStatus) -> Recipient:
    return Recipient(
        name=company.name,
        document_type=DocumentType.CUIT,
        document_number=company.cuit,
        vat_status=status,
    )


def _invoice_a(
    head: _Head,
    items: list[LineItem],
    rates: list[Decimal],
    status: VatStatus = VatStatus.RESPONSABLE_INSCRIPTO,
    *,
    bases: bool = False,
    taxes: tuple[OtherTax, ...] = (),
    **fields: object,
) -> Invoice:
    """`rates` has each line's VAT rate, printed on the line or not. None is an exempt line."""
    net: dict[Decimal, Decimal] = {}
    exempt = ZERO
    for item, rate in zip(items, rates, strict=True):
        if rate is None:
            exempt += item.amount
        else:
            net[rate] = net.get(rate, ZERO) + item.amount
    vat = [
        VatLine(rate=rate, base=base if bases else None, amount=cents(base * rate / 100))
        for rate, base in sorted(net.items(), reverse=True)
    ]
    taxed = sum(net.values(), ZERO)
    total = taxed + exempt + sum(v.amount for v in vat) + sum(t.amount for t in taxes)
    return Invoice(
        document_code=1,
        letter="A",
        issuer=Issuer(
            name=head.issuer.name,
            cuit=head.issuer.cuit,
            vat_status=VatStatus.RESPONSABLE_INSCRIPTO,
        ),
        recipient=_recipient(head.buyer, status),
        items=items,
        net_taxed=taxed,
        exempt=exempt if exempt else None,
        vat=vat,
        other_taxes=list(taxes),
        total=total,
        **{**head.fields, **fields},
    )


def _invoice_b(
    head: _Head, items: list[LineItem], rates: list[Decimal], recipient: Recipient, **fields: object
) -> Invoice:
    """Prices already include VAT, which is only named at the foot."""
    gross: dict[Decimal, Decimal] = {}
    for item, rate in zip(items, rates, strict=True):
        gross[rate] = gross.get(rate, ZERO) + item.amount
    price = sum(gross.values(), ZERO)
    return Invoice(
        document_code=6,
        letter="B",
        issuer=Issuer(
            name=head.issuer.name,
            cuit=head.issuer.cuit,
            vat_status=VatStatus.RESPONSABLE_INSCRIPTO,
        ),
        recipient=recipient,
        items=items,
        subtotal=price,
        total=price,
        transparency_legend=True,
        contained_vat=sum((cents(g * r / (100 + r)) for r, g in gross.items()), ZERO),
        **{**head.fields, **fields},
    )


# --- the scenarios -------------------------------------------------------------------------------


def a_simple(rng: Random, number: int) -> Invoice:
    """One VAT rate, not repeated on the lines, and no base printed next to the VAT."""
    head = _head(rng, number, REGISTERED, BUYERS)
    products = rng.sample(HARDWARE, 4)
    items = [_line(p, Decimal(rng.randrange(1, 12)), _price(rng, *p[1:3])) for p in products]
    return _invoice_a(head, items, [Decimal(21)] * 4)


def a_mixed(rng: Random, number: int) -> Invoice:
    """Two VAT rates, goods sold by weight, and a perception."""
    head = _head(rng, number, REGISTERED[1:3], BUYERS)
    items, rates = [], []
    for product in FOOD:
        rate = Decimal(product[3])
        by_weight = "(kg)" in product[0]
        quantity = Decimal(rng.randrange(1500, 60000)) / 1000 if by_weight else rng.randrange(1, 9)
        items.append(_line(product, Decimal(quantity), _price(rng, *product[1:3]), rate=rate))
        rates.append(rate)
    net = sum(item.amount for item in items)
    perception = OtherTax(description="Percepción IIBB", amount=cents(net * 3 / 100))
    return _invoice_a(head, items, rates, taxes=(perception,))


def a_monotributo(rng: Random, number: int) -> Invoice:
    """To a Monotributo buyer, with the legend that requires and the base next to the VAT."""
    head = _head(rng, number, REGISTERED, SMALL)
    products = rng.sample(HARDWARE, 2)
    items = [
        _line(p, Decimal(rng.randrange(1, 6)), _price(rng, *p[1:3]), rate=Decimal(21))
        for p in products
    ]
    return _invoice_a(
        head,
        items,
        [Decimal(21)] * 2,
        VatStatus.MONOTRIBUTO,
        bases=True,
        monotributo_credit_legend=True,
        subtotal=sum(item.amount for item in items),
    )


def a_dollars(rng: Random, number: int) -> Invoice:
    """In dollars, with an exempt line and an explicit zero for untaxed amounts."""
    head = _head(rng, number, REGISTERED[3:], BUYERS)
    items = [
        _line(p, Decimal(rng.randrange(1, 9)), _price(rng, *p[1:3]), rate=Decimal(21))
        for p in EQUIPMENT
    ]
    items.append(_line(("Libro técnico",), Decimal(2), _price(rng, 20, 60)))
    return _invoice_a(
        head,
        items,
        [Decimal(21)] * 3 + [None],
        currency="DOL",
        exchange_rate=Decimal(rng.randrange(1400000, 1560000)) / 1000,
        net_untaxed=Decimal("0.00"),
    )


def a_long(rng: Random, number: int) -> Invoice:
    """Eighteen lines, some repeated at another price, with discounts and long decimals."""
    head = _head(rng, number, REGISTERED[:1], BUYERS)
    items = []
    for i in range(18):
        product = HARDWARE[i % len(HARDWARE)]
        quantity = Decimal(rng.randrange(1, 60))
        price = _price(rng, *product[1:3]) + Decimal(rng.randrange(1, 100)) / 10000
        discount = cents(quantity * price / 10) if i % 3 == 0 else ZERO
        items.append(_line(product, quantity, price, rate=Decimal(21), discount=discount))
    return _invoice_a(head, items, [Decimal(21)] * 18)


def b_consumer(rng: Random, number: int) -> Invoice:
    """To an unnamed consumer. The lines don't say their VAT rate."""
    head = _head(rng, number, REGISTERED, None)
    products = rng.sample(HARDWARE, 3)
    items = [_line(p, Decimal(rng.randrange(1, 4)), _price(rng, *p[1:3])) for p in products]
    recipient = Recipient(vat_status=VatStatus.CONSUMIDOR_FINAL)
    return _invoice_b(
        head, items, [Decimal(21)] * 3, recipient, contained_indirect_taxes=Decimal("0.00")
    )


def b_big(rng: Random, number: int) -> Invoice:
    """Over the 10,000,000 pesos from which a consumer has to be identified."""
    head = _head(rng, number, REGISTERED[3:], None)
    items = [
        _line(("Grupo electrógeno 60 kVA",), Decimal(1), _price(rng, 14_000_000, 19_000_000)),
        _line(("Instalación y puesta en marcha",), Decimal(1), _price(rng, 700_000, 1_500_000)),
    ]
    recipient = Recipient(
        name="Persona Inventada",
        document_type=DocumentType.DNI,
        document_number="99999912",
        vat_status=VatStatus.CONSUMIDOR_FINAL,
    )
    return _invoice_b(
        head, items, [Decimal(21)] * 2, recipient, contained_indirect_taxes=Decimal("0.00")
    )


def b_exempt(rng: Random, number: int) -> Invoice:
    """To an exempt buyer, with two rates shown on the lines."""
    head = _head(rng, number, REGISTERED[1:3], EXEMPT_BUYERS)
    products = [FOOD[1], FOOD[2], FOOD[3]]
    rates = [Decimal(p[3]) for p in products]
    items = [
        _line(p, Decimal(rng.randrange(1, 20)), _price(rng, *p[1:3]), rate=r)
        for p, r in zip(products, rates, strict=True)
    ]
    return _invoice_b(head, items, rates, _recipient(head.buyer, VatStatus.EXENTO))


def c_services(rng: Random, number: int) -> Invoice:
    """Services by a Monotributo issuer, billed for the month before."""
    head = _head(rng, number, SMALL, BUYERS)
    items = [_line(p, Decimal(1), _price(rng, *p[1:3])) for p in rng.sample(SERVICES, 2)]
    price = sum(item.amount for item in items)
    return Invoice(
        document_code=11,
        letter="C",
        issuer=Issuer(
            name=head.issuer.name, cuit=head.issuer.cuit, vat_status=VatStatus.MONOTRIBUTO
        ),
        recipient=_recipient(head.buyer, VatStatus.RESPONSABLE_INSCRIPTO),
        service_from=date(2026, 11, 1),
        service_to=date(2026, 11, 30),
        items=items,
        subtotal=price,
        total=price,
        **head.fields,
    )


SCENARIOS: dict[str, Callable[[Random, int], Invoice]] = {
    f.__name__: f
    for f in (
        a_simple,
        a_mixed,
        a_monotributo,
        a_dollars,
        a_long,
        b_consumer,
        b_big,
        b_exempt,
        c_services,
    )
}

ADDRESSES = {
    c.cuit: c.address for group in (REGISTERED, BUYERS, SMALL, EXEMPT_BUYERS) for c in group
}

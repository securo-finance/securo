from fastapi import APIRouter

from app.core.config import get_settings

router = APIRouter(prefix="/api/currencies", tags=["currencies"])

CURRENCY_META = {
    "AZN": {"symbol": "₼", "name": "Azerbaijani Manat", "flag": "\U0001F1E6\U0001F1FF"},
    "BRL": {"symbol": "R$", "name": "Real Brasileiro", "flag": "\U0001F1E7\U0001F1F7"},
    "USD": {"symbol": "$", "name": "US Dollar", "flag": "\U0001F1FA\U0001F1F8"},
    "EUR": {"symbol": "\u20ac", "name": "Euro", "flag": "\U0001F1EA\U0001F1FA"},
    "GBP": {"symbol": "\u00a3", "name": "British Pound", "flag": "\U0001F1EC\U0001F1E7"},
    "JPY": {"symbol": "\u00a5", "name": "Japanese Yen", "flag": "\U0001F1EF\U0001F1F5"},
    "CAD": {"symbol": "C$", "name": "Canadian Dollar", "flag": "\U0001F1E8\U0001F1E6"},
    "AUD": {"symbol": "A$", "name": "Australian Dollar", "flag": "\U0001F1E6\U0001F1FA"},
    "CHF": {"symbol": "Fr", "name": "Swiss Franc", "flag": "\U0001F1E8\U0001F1ED"},
    "CNY": {"symbol": "\u00a5", "name": "Chinese Yuan", "flag": "\U0001F1E8\U0001F1F3"},
    "ARS": {"symbol": "$", "name": "Peso Argentino", "flag": "\U0001F1E6\U0001F1F7"},
    "MXN": {"symbol": "$", "name": "Peso Mexicano", "flag": "\U0001F1F2\U0001F1FD"},
    "CLP": {"symbol": "$", "name": "Peso Chileno", "flag": "\U0001F1E8\U0001F1F1"},
    "COP": {"symbol": "$", "name": "Peso Colombiano", "flag": "\U0001F1E8\U0001F1F4"},
    "PEN": {"symbol": "S/", "name": "Sol Peruano", "flag": "\U0001F1F5\U0001F1EA"},
    "UYU": {"symbol": "$U", "name": "Peso Uruguayo", "flag": "\U0001F1FA\U0001F1FE"},
    "INR": {"symbol": "\u20B9", "name": "Indian Rupee", "flag": "\U0001F1EE\U0001F1F3"},
    "SEK": {"symbol": "kr", "name": "Swedish Krona", "flag": "\U0001F1F8\U0001F1EA"},
    "DKK": {"symbol": "kr", "name": "Danish Krone", "flag": "\U0001F1E9\U0001F1F0"},
    "NOK": {"symbol": "kr", "name": "Norwegian Krone", "flag": "\U0001F1F3\U0001F1F4"},
    "PLN": {"symbol": "zł", "name": "Polish Złoty", "flag": "\U0001F1F5\U0001F1F1"},
    "CZK": {"symbol": "Kč", "name": "Czech Koruna", "flag": "\U0001F1E8\U0001F1FF"},
    "HUF": {"symbol": "Ft", "name": "Hungarian Forint", "flag": "\U0001F1ED\U0001F1FA"},
    "RON": {"symbol": "lei", "name": "Romanian Leu", "flag": "\U0001F1F7\U0001F1F4"},
    "CRC": {"symbol": "₡", "name": "Costa Rican Colón", "flag": "\U0001F1E8\U0001F1F7"},
    "IDR": {"symbol": "Rp", "name": "Indonesian Rupiah", "flag": "\U0001F1EE\U0001F1E9"},
    "DOP": {"symbol": "RD$", "name": "Peso Dominicano", "flag": "\U0001F1E9\U0001F1F4"},
    "KZT": {"symbol": "₸", "name": "Kazakhstani Tenge", "flag": "\U0001F1F0\U0001F1FF"},
    "RUB": {"symbol": "₽", "name": "Russian Ruble", "flag": "\U0001F1F7\U0001F1FA"},
    "GTQ": {"symbol": "Q", "name": "Guatemalan Quetzal", "flag": "\U0001F1EC\U0001F1F9"},
    "PHP": {"symbol": "₱", "name": "Philippine Peso", "flag": "\U0001F1F5\U0001F1ED"},
    "UAH": {"symbol": "₴", "name": "Ukrainian Hryvnia", "flag": "\U0001F1FA\U0001F1E6"},
    "NZD": {"symbol": "NZ$", "name": "New Zealand Dollar", "flag": "\U0001F1F3\U0001F1FF"},
    "VND": {"symbol": "₫", "name": "Vietnamese Dong", "flag": "\U0001F1FB\U0001F1F3"},
    "SGD": {"symbol": "S$", "name": "Singapore Dollar", "flag": "\U0001F1F8\U0001F1EC"},
    "TRY": {"symbol": "₺", "name": "Turkish Lira", "flag": "\U0001F1F9\U0001F1F7"},
    "PKR": {"symbol": "₨", "name": "Pakistani Rupee", "flag": "\U0001F1F5\U0001F1F0"},
    "MDL": {"symbol": "L", "name": "Moldovan Leu", "flag": "\U0001F1F2\U0001F1E9"},
    "AED": {"symbol": "د.إ", "name": "UAE Dirham", "flag": "\U0001F1E6\U0001F1EA"},
    "THB": {"symbol": "\u0e3f", "name": "Thai Baht", "flag": "\U0001F1F9\U0001F1ED"},
    "EGP": {"symbol": "E£", "name": "Egyptian Pound", "flag": "\U0001F1EA\U0001F1EC"},
    "MYR": {"symbol": "RM", "name": "Malaysian Ringgit", "flag": "\U0001F1F2\U0001F1FE"},
    "SAR": {"symbol": "ر.س", "name": "Saudi Riyal", "flag": "\U0001F1F8\U0001F1E6"},
    "QAR": {"symbol": "ر.ق", "name": "Qatari Riyal", "flag": "\U0001F1F6\U0001F1E6"},
    "JMD": {"symbol": "J$", "name": "Jamaican Dollar", "flag": "\U0001F1EF\U0001F1F2"},
    "RSD": {"symbol": "RSD", "name": "Serbian Dinar", "flag": "\U0001F1F7\U0001F1F8"},
    "MKD": {"symbol": "ден", "name": "Macedonian Denar", "flag": "\U0001F1F2\U0001F1F0"},
    "HKD": {"symbol": "HK$", "name": "Hong Kong Dollar", "flag": "\U0001F1ED\U0001F1F0"},
    "TWD": {"symbol": "NT$", "name": "New Taiwan Dollar", "flag": "\U0001F1F9\U0001F1FC"},
    "ZAR": {"symbol": "R", "name": "South African Rand", "flag": "\U0001F1FF\U0001F1E6"},
    "GEL": {"symbol": "₾", "name": "Georgian Lari", "flag": "\U0001F1EC\U0001F1EA"},
    "ILS": {"symbol": "₪", "name": "Israeli New Shekel", "flag": "\U0001F1EE\U0001F1F1"},
    "TZS": {"symbol": "TSh", "name": "Tanzanian Shilling", "flag": "\U0001F1F9\U0001F1FF"},
    "MAD": {"symbol": "DH", "name": "Moroccan Dirham", "flag": "\U0001F1F2\U0001F1E6"},
    "ISK": {"symbol": "kr", "name": "Icelandic Króna", "flag": "\U0001F1EE\U0001F1F8"},
}


@router.get("")
async def list_currencies():
    """Return the list of supported currencies configured for this instance."""
    settings = get_settings()
    codes = [c.strip() for c in settings.supported_currencies.split(",") if c.strip()]

    currencies = []
    for code in codes:
        meta = CURRENCY_META.get(code, {})
        currencies.append({
            "code": code,
            "symbol": meta.get("symbol", code),
            "name": meta.get("name", code),
            "flag": meta.get("flag", ""),
        })

    return currencies

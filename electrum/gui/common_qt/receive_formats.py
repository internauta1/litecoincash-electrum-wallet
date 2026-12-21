from electrum import bitcoin, constants
from electrum.i18n import _
from electrum.invoices import PR_UNPAID
from electrum.wallet import InternalAddressCorruption


def receive_formats(wallet):
    """Keep the desktop and mobile choices in the same order."""
    pt = (wallet.config.LOCALIZATION_LANGUAGE or '').startswith('pt')
    options = {
        'p2wpkh': ('lcc1', 'Recomendado' if pt else _('Recommended'), '#21a366'),
        'p2wpkh-p2sh': ('M', 'Compatibilidade' if pt else _('Compatibility'), '#3182ce'),
        'p2pkh': ('C', _('Legacy'), '#ed8936'),
    }
    choices = []
    for script in wallet.get_receive_formats():
        prefix, title, color = options[script]
        choices.append(dict(script=script, label=f'{prefix} \u2014 {title}', color=color))
    return choices


def old_p2sh_copy(wallet, request) -> dict:
    """Offer the historical encoding of an active M request, never a new wallet address.

    LCC Core decodes both version bytes to the same CScriptID. Keep version 5
    out of general payment parsing because it also identifies Bitcoin P2SH.
    """
    if constants.net is not constants.BitcoinMainnet or not request or request.is_lightning():
        return {}
    address = request.get_address()
    if not address or not address.startswith('M') or not bitcoin.is_b58_address(address):
        return {}
    if (wallet.get_request(request.get_id()) is not request
            or not wallet.is_deterministic() or wallet.is_watching_only()
            or not wallet.is_mine(address) or wallet.is_change(address)
            or wallet.get_invoice_status(request) != PR_UNPAID):
        return {}
    try:
        wallet.check_address_for_corruption(address)
    except InternalAddressCorruption:
        return {}
    version, script_hash = bitcoin.b58_address_to_hash160(address)
    if version != constants.net.ADDRTYPE_P2SH:
        return {}
    alias = bitcoin.hash160_to_b58_address(script_hash, constants.BitcoinMainnet.ADDRTYPE_P2SH_OLD)
    if (wallet.config.LOCALIZATION_LANGUAGE or '').startswith('pt'):
        label = 'Ver formato antigo (3…)'
        warning = ('Apenas para Litecoin Cash (LCC). O Bitcoin também usa o prefixo 3. '
                   'Confirma que o remetente selecionou a rede LCC.\n\n'
                   'Estes dois endere\u00e7os t\u00eam o mesmo destino. O pedido e o QR mant\u00eam o formato M.\n'
                   '{}\n{}\n\nCopiar s\u00f3 o endere\u00e7o antigo (3…), sem o montante?')
    else:
        label = _('Show old format (3…)')
        warning = _('Litecoin Cash (LCC) only. Bitcoin also uses the prefix 3. '
                    'Check that the sender has selected the LCC network.\n\n'
                    'Both addresses have the same destination. The request and QR keep the M format.\n'
                    '{}\n{}\n\nCopy only the old address (3…), without the amount?')
    return dict(address=alias, label=label, warning=warning.format(address, alias))

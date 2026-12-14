from electrum.i18n import _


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
        choices.append(dict(script=script, label=f'{prefix} — {title}', color=color))
    return choices

"""Select the Paper gateway for the configured execution venue."""

from infrastructure.venue import configured_venue


def paper_gateway_type(config):
    configured_venue(config)
    from gateway.binance.paper_gateway import BinancePaperGateway

    return BinancePaperGateway

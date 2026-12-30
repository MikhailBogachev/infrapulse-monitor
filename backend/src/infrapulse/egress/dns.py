import socket
from dataclasses import dataclass
from ipaddress import ip_address
from time import monotonic

import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdataclass
import dns.rdatatype

from infrapulse.egress.policy import Address


class ResolutionError(ValueError):
    pass


@dataclass(frozen=True)
class Resolver:
    address: Address
    port: int = 53

    def _query(self, query: dns.message.Message, deadline: float) -> dns.message.QueryMessage:
        family = socket.AF_INET if self.address.version == 4 else socket.AF_INET6
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            # A connected UDP socket receives only from the configured resolver.
            sock.connect((str(self.address), self.port))
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ResolutionError
            sock.settimeout(remaining)
            sock.send(query.to_wire())
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ResolutionError
            sock.settimeout(remaining)
            response = dns.message.from_wire(sock.recv(65535), raise_on_truncation=True)
        if (
            monotonic() >= deadline
            or not isinstance(response, dns.message.QueryMessage)
            or not query.is_response(response)
            or response.flags & dns.flags.TC
            or response.rcode() != dns.rcode.NOERROR
        ):
            raise ResolutionError
        return response

    def resolve(self, host: str, budget: float) -> tuple[Address, ...]:
        """Ask the configured numeric resolver, using one deadline for both families."""
        deadline = monotonic() + budget
        answers: list[Address] = []
        for record_type in (dns.rdatatype.A, dns.rdatatype.AAAA):
            try:
                query = dns.message.make_query(f"{host}.", record_type)
                response = self._query(query, deadline)
                chain = response.resolve_chaining()
                if chain.answer is None:
                    # Require evidence of NODATA before using the other family's answer.
                    if not any(
                        rrset.rdtype == dns.rdatatype.SOA
                        and rrset.rdclass == dns.rdataclass.IN
                        and chain.canonical_name.is_subdomain(rrset.name)
                        for rrset in response.authority
                    ):
                        raise ResolutionError
                if any(len(alias) != 1 for alias in chain.cnames):
                    raise ResolutionError
                for rrset in response.answer:
                    if rrset is chain.answer:
                        answers.extend(ip_address(record.to_text()) for record in rrset)
                    elif not any(rrset is alias for alias in chain.cnames):
                        raise ResolutionError
            except (dns.exception.DNSException, OSError, ValueError):
                raise ResolutionError from None
        if not answers:
            raise ResolutionError
        return tuple(sorted(set(answers), key=lambda address: (address.version, int(address))))

# DocGraph Pro — Commercial License Agreement

**Version 1.0 · Effective upon execution of an Order Form**

These are the complete commercial license terms for DocGraph Pro. The agreement
is formed when the Licensor and Licensee execute an Order Form (Schedule B)
referencing these terms. Have counsel review before first customer execution;
list prices in Schedule A are the Licensor's suggested pricing and may be
adjusted per Order Form.

**Licensor**: **Global Predictive Analytics Ltd**, trading as DocGraph
(docgraph.co.uk). Company number: ________ (insert before execution).
**Contact**: info@globalpredictive.com

---

## 1. Definitions

- **"Licensed Work"**: the DocGraph Pro software (`docgraph-pro` package,
  including its dashboard, workers, API, and documentation), in source or
  object form, and all Updates provided under this Agreement.
- **"Core"**: the `docgraph-kg` package, licensed separately under Apache-2.0.
- **"Licensee"**: the organization executing an Order Form, including its
  Affiliates.
- **"Affiliate"**: an entity controlling, controlled by, or under common
  control with Licensee (>50% ownership or equivalent).
- **"Deployment"**: a distinct production installation or hosted instance of
  the Licensed Work.
- **"Document Volume"**: the number of documents ingested by the Licensed Work
  for Licensee's benefit in a License Year, as measured by the Licensed Work's
  built-in ingestion records.
- **"License Year"**: each 12-month period from the Order Form effective date.
- **"Order Form"**: the ordering document specifying tier, fees, term, and
  any negotiated variations (Schedule B).
- **"Update"**: any patch, minor, or major version of the Licensed Work
  released by Licensor during the paid term.
- **"AGPL"**: the GNU Affero General Public License v3.0 or later.

## 2. License grant

2.1 **Commercial rights.** Subject to payment of fees and compliance with
this Agreement, Licensor grants Licensee a non-exclusive, non-transferable
(except as permitted in §13.2), worldwide license during the term to:

(a) use, reproduce, and modify the Licensed Work internally;
(b) embed and distribute the Licensed Work **as part of** Licensee's products
    and services, in source or object form, to Licensee's customers;
(c) operate the Licensed Work as a hosted or managed service for Licensee's
    customers;
(d) permit contractors to exercise (a)–(c) solely on Licensee's behalf,
    provided they are bound by written obligations at least as protective as
    this Agreement and Licensee remains responsible for their acts.

2.2 **No AGPL obligations.** Exercise of the rights in §2.1 is **not** subject
to the AGPL, including its network source-disclosure clause, for the licensed
scope. Licensee's own code, modifications, and combined works may remain
proprietary.

2.3 **Core unaffected.** The Core remains licensed under Apache-2.0
independently of this Agreement.

2.4 **Evaluation.** Before purchase, Licensee may evaluate the Licensed Work
for 30 days at no charge, for internal non-production use only.

## 3. Restrictions

Licensee shall not:

(a) redistribute the Licensed Work **on a standalone basis** as an open-source,
    source-available, or competing commercial product (embedding within
    Licensee's own products/services per §2.1 is permitted);
(b) remove or obscure copyright, license, or attribution notices;
(c) sublicense except to Affiliates and contractors as permitted in §2.1;
(d) use the Licensed Work to develop a product that directly competes with
    DocGraph Pro's standalone distribution, or reverse-engineer license-key
    mechanisms if any;
(e) exceed the Document Volume or Deployment limits of its tier without a
    true-up Order Form (§5.4).

## 4. Dual-licensing boundary

4.1 The Licensed Work is publicly available under AGPL-3.0-or-later. This
Agreement is an alternative license for the scope in §2.1; it does not
restrict rights anyone holds under the AGPL for AGPL-compliant use.

4.2 Versions of the Licensed Work released **before** the dual-licensing
change remain available under Apache-2.0; this Agreement covers versions
released under the dual-license model.

4.3 Contributions to the public repository are made under AGPL (with DCO/CLA
as published); they do not grant Licensee rights beyond this Agreement.

## 5. Fees, orders, payment

5.1 **Tiers and fees** are specified in Schedule A and the Order Form. Fees
are annual, per License Year, unless the Order Form states otherwise.

5.2 **Payment**: net 30 days from invoice. Undisputed overdue amounts accrue
interest at 4% above the Bank of England base rate. Fees are exclusive of
taxes; Licensee pays applicable taxes (excluding taxes on Licensor's income).

5.3 **Renewal pricing**: Licensor may adjust list prices at renewal with at
least 60 days' notice; renewal at then-current list or as agreed in the Order
Form.

5.4 **True-up**: if Document Volume or Deployments exceed the tier, Licensee
shall notify Licensor and execute a true-up Order Form within 30 days;
overage is billed pro-rata for the remainder of the License Year at the
next tier's rate.

## 6. Support and maintenance

6.1 During the paid term Licensor provides:

(a) **Updates**: all versions released during the term, including security
    patches;
(b) **Support** per tier (Schedule A): business-hours email support (Team),
    priority support (Business), 24×7 option (Enterprise);
(c) **Response targets** for production-down (P1) incidents: 4 business hours
    (Team/Business), 1 hour (Enterprise 24×7); P2 (degraded): 1 business day;
    P3 (general): 3 business days. Targets are commercially reasonable
    efforts, not guaranteed resolutions.

6.2 Support covers the current and immediately preceding major version.
Licensor may end-of-life a version with 12 months' notice.

6.3 Exclusions: support does not cover issues caused by Licensee modifications
not provided by Licensor, third-party infrastructure, or use outside the
documentation; Licensor may offer such work as paid services.

## 7. Term, renewal, termination

7.1 **Term**: initial term per Order Form (default 1 License Year),
auto-renewing for successive 1-year terms unless either party gives notice
≥60 days before renewal.

7.2 **Termination for cause**: either party may terminate for material breach
not cured within 30 days of written notice. Licensor may suspend for
non-payment after 15 days' notice.

7.3 **Effect of termination**: Licensee ceases new use of the Licensed Work
except the fallback in §7.4; embedded distributions already shipped to
Licensee's customers may continue to be used by those customers.

7.4 **Perpetual fallback**: upon termination or non-renewal **other than for
Licensee's uncured breach**, Licensee retains a perpetual, non-exclusive
license (without support or Updates) to the versions of the Licensed Work
first released during the paid term, for the same scope as §2.1.

7.5 §§3, 4, 8–13 survive termination.

## 8. Compliance records

Licensee shall keep reasonable records of Document Volume and Deployments
(the Licensed Work's built-in ingestion and usage records suffice). Upon
≥30 days' notice, not more than once per License Year, Licensor may review
such records remotely or on-site during business hours, at Licensor's cost,
subject to Licensee's security policies. Any shortfall is trued up per §5.4.

## 9. Confidentiality

Each party shall protect the other's non-public information (including
non-public source, pricing, and security details) with at least reasonable
care, use it only to perform this Agreement, and disclose it only to
personnel/contractors bound by equivalent obligations. Exclusions: information
that is public, independently developed, rightfully received, or required to
be disclosed by law (with notice where permitted). The public AGPL-licensed
source is not Confidential Information. Obligations last 3 years after
termination.

## 10. Warranty

10.1 Licensor warrants that for **90 days** from delivery the Licensed Work
will perform materially in accordance with its documentation. Licensee's
exclusive remedy: repair, replacement, or refund of fees for the affected
period, at Licensor's option.

10.2 Licensor warrants it has the right to grant this license.

10.3 **Disclaimer**: except §10.1–10.2, the Licensed Work is provided "as is";
Licensor disclaims all other warranties, express or implied, including
merchantability, fitness for a particular purpose, and non-infringement, to
the extent permitted by law. Licensor does not warrant uninterrupted or
error-free operation.

## 11. Indemnity

11.1 Licensor shall defend Licensee against third-party claims that the
Licensed Work as provided by Licensor infringes a UK/EU/US patent, copyright,
or trade secret, and pay resulting damages and costs, provided Licensee gives
prompt notice, sole control of the defense, and reasonable cooperation.

11.2 Exclusions: claims arising from Licensee modifications, combination with
items not provided by Licensor (where the claim would not arise but for the
combination), use outside documentation, or Licensee's continued use after
notice of infringement where a non-infringing version was offered.

11.3 If the Licensed Work becomes (or in Licensor's opinion is likely to
become) the subject of a claim, Licensor may procure the right to continue
use, modify/replace it to be non-infringing without material loss of
function, or terminate and refund prepaid unused fees. This §11 states
Licensee's exclusive remedy for infringement claims.

## 12. Limitation of liability

12.1 Neither party is liable for indirect, special, incidental, or
consequential damages, or lost profits/revenue/data, even if advised of the
possibility.

12.2 Each party's aggregate liability arising out of this Agreement is capped
at the **fees paid or payable in the 12 months preceding the first claim**.

12.3 Exclusions from §12.1–12.2: liability that cannot be excluded by law
(death/personal injury caused by negligence, fraud), Licensee's payment
obligations, breach of §3 (restrictions) or §9 (confidentiality), and
Licensor's §11 indemnity obligations (capped at 2× the §12.2 amount).

## 13. General

13.1 **Notices**: in writing to the addresses in the Order Form; email with
confirmation is sufficient for routine notices.
13.2 **Assignment**: neither party may assign without consent, except to a
successor in a merger/acquisition of substantially all assets, with notice.
13.3 **Governing law & jurisdiction**: England & Wales; the courts of England
and Wales have exclusive jurisdiction.
13.4 **Severability**: unenforceable provisions are modified to the minimum
extent necessary; the remainder stands.
13.5 **Waiver**: no waiver unless in writing; failure to enforce is not waiver.
13.6 **Entire agreement**: these terms + the Order Form supersede prior
discussions; variations only in writing signed by both parties.
13.7 **Counterparts / electronic signature**: permitted.
13.8 **Export compliance**: each party complies with applicable export control
and sanctions laws.
13.9 **Independent contractors**: no partnership, agency, or employment is
created.
13.10 **Force majeure**: neither party is liable for delays caused by events
beyond reasonable control (payment obligations excepted).

---

## Schedule A — Tiers and suggested list prices

List prices in GBP per License Year, exclusive of taxes. The Licensor may
adjust these per Order Form; they are the published starting point.

| Tier | Document Volume / year | Deployments | List price | Support |
|---|---|---|---|---|
| **Team** | ≤ 100,000 | 1 production | £4,900 | Business-hours email; P1 4 business hours |
| **Business** | ≤ 1,000,000 | ≤ 3 production | £14,900 | Priority; P1 4 business hours |
| **Enterprise** | Unlimited (fair-use) | Unlimited | from £39,900 (custom) | 24×7 option; P1 1 hour; named contact; negotiated SLA |

- **Evaluation**: 30 days, internal non-production, no charge (§2.4).
- **True-up**: next-tier pro-rata per §5.4.
- **Enterprise fair-use**: volume negotiated in the Order Form; sustained
  abuse may be re-tiered at renewal with notice.
- Discounts for multi-year prepayment and early-stage companies at Licensor's
  discretion.

## Schedule B — Order Form (template)

```
Order Form No.: ____            Date: ____
Licensor: Global Predictive Analytics Ltd (company no. ________), address: ________
Licensee: [legal entity, company no., address]

Licensed Work: DocGraph Pro (docgraph-pro), versions released under the
dual-license model, including Updates during the term.
Tier: [Team | Business | Enterprise]
Document Volume limit: ____ / License Year
Deployment limit: ____
Initial term: ____ (start date: ____), auto-renew per §7.1
Fees: £____ per License Year, invoiced [annually in advance], net 30
Support level: ____
Negotiated variations to the Commercial License Agreement v1.0: ____

Signed for Licensor: ____________  Name/Title: ____________  Date: ____
Signed for Licensee: ____________  Name/Title: ____________  Date: ____
```

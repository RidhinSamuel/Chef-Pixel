"""Allow-list vocabulary for cloud payloads (ARCHITECTURE 7b).

Words in this list are sent to a cloud model as they are; every other alphabetic word is masked
(``pii.mask_for_cloud``). French and English invoice terms, months and days, units, currencies and
common function words, matched case- and accent-insensitively. Words that are also common first
names or surnames (``rose``, ``martin``, ``blanc``, ``pierre``...) are deliberately left out, and
``pii.FIRST_NAMES`` is removed from the list in any case. Adding a word here means it may reach a
cloud model: only add words that can never be a person's name.
"""
from __future__ import annotations

_WORDS = """
facture factures invoice invoices avoir avoirs credit debit note notes bill bills billing facturation
devis quote quotation proforma pro forma acompte deposit relance reminder rappel duplicata duplicate
copie copy original originale
numero number num no nr ref reference references refs code id identifiant
date dates du au le la les l d de des en a à aux et ou and or of the to for from by on in at with
sans without per par pour sur sous avec dans entre vers chez this that these those ce cet cette ces
votre vos notre nos your our their leur leurs its son sa ses mon ma mes un une an a is are be been
est sont sera etre être has have avoir was were will shall may doit due payable paid payé payee
echeance échéance emission émission livraison delivery expedition expédition shipping shipped ship
reception réception commande commandes order orders purchase po bon bc bl cde
client clients customer customers fournisseur fournisseurs supplier suppliers vendor vendors vendeur
acheteur buyer seller emetteur émetteur destinataire recipient adresse address addresses siege siège
societe société company companies entreprise etablissement établissement
tva vat tax taxes taxe ht ttc hors toutes comprises net gross brut excl incl excluding including
total totaux totals sous-total subtotal sub montant montants amount amounts somme sum solde balance
prix price prices unitaire unit units unite unité pu qte qté quantite quantité quantity qty
taux rate rates remise remises discount discounts rabais escompte frais fee fees charge charges
port transport transports emballage packaging montant
designation désignation description descriptions article articles item items produit produits product
products service services prestation prestations ligne lignes line lines detail détail details
lot lots ref poids weight kg g t tonne tonnes l litre litres ml m m2 m3 cm mm km h heure heures hour hours
jour jours day days mois month months an ans annee année year years semaine week weeks minute minutes
piece pièce pieces pièces pcs pc pce ea each u un unité forfait flat colis parcel parcels palette
palettes pallet pallets carton cartons boite boîte box boxes sac sacs bag bags rouleau rouleaux roll
paiement payment payments reglement règlement settlement virement transfer wire cheque chèque check
carte card especes espèces cash prelevement prélèvement direct debit banque bank bancaire iban bic swift
rib compte account terms conditions condition generales générales general vente ventes sale sales
achat achats penalite pénalité penalites pénalités retard late interest interets intérêts indemnite
indemnité forfaitaire recouvrement recovery escompte jours net fin end month mois
contact contacts tel tél telephone téléphone phone fax email mail courriel web site www http https
siret siren rcs naf ape capital social eori duns ein tin rc sas sarl sa eurl sasu snc ltd llc inc gmbh
plc bv nv ag co corp limited
page pages sur of de total
janvier fevrier février mars avril mai juin juillet aout août septembre octobre novembre decembre décembre
january february march april may june july august september october november december
jan janv feb fev fév févr mar apr avr jun jul juil aug sep sept oct nov dec déc
lundi mardi mercredi jeudi vendredi samedi dimanche
monday tuesday wednesday thursday friday saturday sunday
eur euro euros usd dollar dollars gbp pound pounds chf yen
merci thanks thank you vous nous je i we please veuillez trouver find ci-joint joint attached attachment
piece-jointe pièce-jointe bonjour hello dear madame monsieur mr mrs ms mme mlle cordialement regards
best kind sincerely salutations
oui non yes no si if not pas ne plus moins more less only seulement aussi also tout tous toute toutes all
any some chaque every other autre autres meme même same new nouveau nouvelle ancien old
avant before apres après after depuis since jusqu until till upon selon according conforme
selon suivant following ci-dessous below ci-dessus above voir see
reçu recu received envoye envoyé sent emis émis issued etabli établi
credit note avoir annulation cancellation rectificative corrective corrected correction remboursement
refund retour return returns
acier aciers steel inox stainless aluminium aluminum fer iron metal métal tole tôle sheet plaque plate
tube tubes barre barres bar bars profil profile cornière angle vis screw screws boulon boulons bolt bolts
ecrou écrou écrous nut nuts rondelle rondelles washer washers cheville chevilles anchor
roulement roulements bearing bearings joint gasket huile oil peinture paint coating revetement
pneu pneus tyre tyres tire tires selle selles saddle chambre air inner tube velo vélo bike bicycle
malt houblon houblons hops verre glass bouteille bouteilles bottle bottles futs fût fûts keg kegs
outil outils tool tools
standard premium express urgent zone grade type modele modèle model taille size couleur color colour
noir black gris grey gray rouge red bleu blue vert green jaune yellow
mm cm diam diametre diamètre epaisseur épaisseur thickness longueur length largeur width hauteur height
x par per
cedex france
"""


def _fold(w: str) -> str:
    import unicodedata

    w = unicodedata.normalize("NFKD", w)
    return "".join(c for c in w if not unicodedata.combining(c)).casefold()


# Currency words and every ISO code the parser knows (normalize._ISO_CODES): never a person's name,
# and the model needs them to report the currency (an INR invoice once came back with none).
_CURRENCY_WORDS = "currency currencies devise devises monnaie"


def _build() -> frozenset[str]:
    words = {_fold(w) for w in _WORDS.split()} | {_fold(w) for w in _CURRENCY_WORDS.split()}
    try:
        from .normalize import _ISO_CODES
        words |= {_fold(c) for c in _ISO_CODES}
    except Exception:  # noqa: BLE001
        pass
    try:
        from .pii import FIRST_NAMES
    except Exception:  # noqa: BLE001
        FIRST_NAMES = frozenset()  # noqa: N806
    return frozenset(w for w in words if w and w not in FIRST_NAMES)


VOCAB: frozenset[str] = frozenset()


def is_allowed(word: str) -> bool:
    """True when ``word`` (one alphabetic token) may be sent to a cloud model as it is."""
    global VOCAB
    if not VOCAB:
        VOCAB = _build()
    return _fold(word) in VOCAB

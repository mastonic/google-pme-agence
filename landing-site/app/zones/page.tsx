import type { Metadata } from 'next'
import { abs, breadcrumbs, itemList, ORG_ID, pageMeta } from '../seo/seo'
import { JsonLd } from '../components/JsonLd'
import { PageHero, SubShell } from '../components/SubShell'
import { DEPTS, cityPath, deptPath } from './zones'
import { siteHref } from '../seo/domains'

const TITLE = 'Zones desservies : France métropolitaine et outre-mer'
const DESC = 'Fiche Google, site internet et réceptionniste IA pour artisans et commerçants de tous les départements français et des territoires d’outre-mer.'

export const metadata: Metadata = pageMeta({ title: TITLE, description: DESC, path: '/zones/' })

export default function Zones() {
  return (
    <SubShell variant="main">
      <JsonLd
        items={[
          breadcrumbs([['Accueil', '/'], ['Zones desservies', '/zones/']]),
          { '@type': 'CollectionPage', name: 'Zones desservies', url: abs('/zones/'), inLanguage: 'fr-FR', publisher: { '@id': ORG_ID } },
          itemList('Exemples de guides locaux', DEPTS.flatMap((d) => [[`${d.name} (${d.code})`, deptPath(d)] as [string, string], ...d.cities.map((c) => [c.name, cityPath(d, c)] as [string, string])])),
        ]}
      />
      <PageHero
        eyebrow="Zones desservies"
        title="Visible et joignable dans votre commune."
        lead="Pulse Locale PME accompagne les entreprises à distance dans tous les départements français et les territoires d’outre-mer (DOM-TOM). Les guides ci-dessous sont des exemples, pas une liste des zones couvertes."
      >
        <a href={siteHref('/info/outil-gratuit/')} className="btn btn-primary">Tester ma visibilité en 30 s →</a>
      </PageHero>
      {DEPTS.map((d) => (
        <section key={d.slug} className="wrap section">
          <h2 className="h2"><a href={siteHref(deptPath(d))}>{d.name} ({d.code})</a></h2>
          <div className="grid-280" style={{ marginTop: 24 }}>
            {d.cities.map((c) => (
              <a key={c.slug} href={siteHref(cityPath(d, c))} className="card" data-reveal="stagger">
                <span className="card-tag">{d.name} · {d.code}</span>
                <h3 style={{ fontSize: 20 }}>{c.name}</h3>
                <p>{c.communes.slice(1, 5).join(', ')}…</p>
                <span className="link-underline">Voir la page →</span>
              </a>
            ))}
          </div>
        </section>
      ))}
    </SubShell>
  )
}

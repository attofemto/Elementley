// Lucide 1.91.0, commit bc3f40176b3c9a1a1a926652a1c4de414d8d6356
// Geometry from https://github.com/lucide-icons/lucide/tree/bc3f40176b3c9a1a1a926652a1c4de414d8d6356/icons
// The waves choice uses Lucide's waves-horizontal.svg.
// See collection-icons.LICENSE.txt for the ISC and Feather MIT notices.
const artwork = [
  ["atom", "Atom", `
    <circle cx="12" cy="12" r="1"/>
    <path d="M20.2 20.2c2.04-2.03.02-7.36-4.5-11.9-4.54-4.52-9.87-6.54-11.9-4.5-2.04 2.03-.02 7.36 4.5 11.9 4.54 4.52 9.87 6.54 11.9 4.5"/>
    <path d="M15.7 15.7c4.52-4.54 6.54-9.87 4.5-11.9-2.03-2.04-7.36-.02-11.9 4.5-4.52 4.54-6.54 9.87-4.5 11.9 2.03 2.04 7.36.02 11.9-4.5"/>
  `],
  ["microscope", "Microscope", `
    <path d="M6 18h8"/>
    <path d="M3 22h18"/>
    <path d="M14 22a7 7 0 1 0 0-14h-1"/>
    <path d="M9 14h2"/>
    <path d="M9 12a2 2 0 0 1-2-2V6h6v4a2 2 0 0 1-2 2Z"/>
    <path d="M12 6V3a1 1 0 0 0-1-1H9a1 1 0 0 0-1 1v3"/>
  `],
  ["telescope", "Telescope", `
    <path d="m10.065 12.493-6.18 1.318a.934.934 0 0 1-1.108-.702l-.537-2.15a1.07 1.07 0 0 1 .691-1.265l13.504-4.44"/>
    <path d="m13.56 11.747 4.332-.924"/>
    <path d="m16 21-3.105-6.21"/>
    <path d="M16.485 5.94a2 2 0 0 1 1.455-2.425l1.09-.272a1 1 0 0 1 1.212.727l1.515 6.06a1 1 0 0 1-.727 1.213l-1.09.272a2 2 0 0 1-2.425-1.455z"/>
    <path d="m6.158 8.633 1.114 4.456"/>
    <path d="m8 21 3.105-6.21"/>
    <circle cx="12" cy="13" r="2"/>
  `],
  ["flask-conical", "Conical flask", `
    <path d="M14 2v6a2 2 0 0 0 .245.96l5.51 10.08A2 2 0 0 1 18 22H6a2 2 0 0 1-1.755-2.96l5.51-10.08A2 2 0 0 0 10 8V2"/>
    <path d="M6.453 15h11.094"/>
    <path d="M8.5 2h7"/>
  `],
  ["flask-round", "Round flask", `
    <path d="M10 2v6.292a7 7 0 1 0 4 0V2"/>
    <path d="M5 15h14"/>
    <path d="M8.5 2h7"/>
  `],
  ["beaker", "Beaker", `
    <path d="M4.5 3h15"/>
    <path d="M6 3v16a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2V3"/>
    <path d="M6 14h12"/>
  `],
  ["dna", "DNA", `
    <path d="m10 16 1.5 1.5"/>
    <path d="m14 8-1.5-1.5"/>
    <path d="M15 2c-1.798 1.998-2.518 3.995-2.807 5.993"/>
    <path d="m16.5 10.5 1 1"/>
    <path d="m17 6-2.891-2.891"/>
    <path d="M2 15c6.667-6 13.333 0 20-6"/>
    <path d="m20 9 .891.891"/>
    <path d="M3.109 14.109 4 15"/>
    <path d="m6.5 12.5 1 1"/>
    <path d="m7 18 2.891 2.891"/>
    <path d="M9 22c1.798-1.998 2.518-3.995 2.807-5.993"/>
  `],
  ["circuit-board", "Circuit board", `
    <rect width="18" height="18" x="3" y="3" rx="2"/>
    <path d="M11 9h4a2 2 0 0 0 2-2V3"/>
    <circle cx="9" cy="9" r="2"/>
    <path d="M7 21v-4a2 2 0 0 1 2-2h4"/>
    <circle cx="15" cy="15" r="2"/>
  `],
  ["aperture", "Optical aperture", `
    <circle cx="12" cy="12" r="10"/>
    <path d="m14.31 8 5.74 9.94"/>
    <path d="M9.69 8h11.48"/>
    <path d="m7.38 12 5.74-9.94"/>
    <path d="M9.69 16 3.95 6.06"/>
    <path d="M14.31 16H2.83"/>
    <path d="m16.62 12-5.74 9.94"/>
  `],
  ["magnet", "Magnet", `
    <path d="m12 15 4 4"/>
    <path d="M2.352 10.648a1.205 1.205 0 0 0 0 1.704l2.296 2.296a1.205 1.205 0 0 0 1.704 0l6.029-6.029a1 1 0 1 1 3 3l-6.029 6.029a1.205 1.205 0 0 0 0 1.704l2.296 2.296a1.205 1.205 0 0 0 1.704 0l6.365-6.367A1 1 0 0 0 8.716 4.282z"/>
    <path d="m5 8 4 4"/>
  `],
  ["orbit", "Orbit", `
    <path d="M20.341 6.484A10 10 0 0 1 10.266 21.85"/>
    <path d="M3.659 17.516A10 10 0 0 1 13.74 2.152"/>
    <circle cx="12" cy="12" r="3"/>
    <circle cx="19" cy="5" r="2"/>
    <circle cx="5" cy="19" r="2"/>
  `],
  ["waves", "Waves", `
    <path d="M2 12q2.5 2 5 0t5 0 5 0 5 0"/>
    <path d="M2 19q2.5 2 5 0t5 0 5 0 5 0"/>
    <path d="M2 5q2.5 2 5 0t5 0 5 0 5 0"/>
  `],
  ["chart-no-axes-combined", "Data chart", `
    <path d="M12 16v5"/>
    <path d="M16 14.639V21"/>
    <path d="M20 10.656V21"/>
    <path d="m22 3-8.646 8.646a.5.5 0 0 1-.708 0L9.354 8.354a.5.5 0 0 0-.707 0L2 15"/>
    <path d="M4 18.463V21"/>
    <path d="M8 14.656V21"/>
  `],
  ["lightbulb", "Light bulb", `
    <path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5"/>
    <path d="M9 18h6"/>
    <path d="M10 22h4"/>
  `],
];

export const collectionIcons = artwork.map(([id, label]) => ({ id, label }));

const shapes = new Map(artwork.map(([id, , markup]) => [id, markup]));

export function collectionIcon(id) {
  const shape = shapes.get(id);
  if (!shape) return "";
  return `<svg class="collection-icon" aria-hidden="true" focusable="false" viewBox="0 0 24 24"
    fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${shape}</svg>`;
}

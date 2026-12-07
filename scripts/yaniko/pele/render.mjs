import { readFileSync } from 'node:fs';
import { Resvg } from '@resvg/resvg-js';
import { render } from 'pele';

const fontFamily = 'NanumGothic';
const fonts = '/opt/yaniko-bot-discord-fonts';

// resvg does not resolve CSS variables or font shorthand.
function standaloneSvg(svg) {
  const end = svg.indexOf('>');
  const root = svg.slice(0, end);
  const properties = new Map(
    Array.from(root.matchAll(/(--_[\w-]+):([^;"]+)/g), ([, name, value]) => [name, value])
  );
  const resolve = (markup) => {
    for (let pass = 0; pass < 4 && markup.includes('var(--'); pass++) {
      markup = markup.replace(/var\((--[\w-]+)(?:,([^()]*))?\)/g,
        (_match, name, fallback) => properties.get(name) ?? fallback ?? 'inherit');
    }
    return markup;
  };
  return resolve(root) + ' font-size="24" font-family="NanumGothic"' +
    svg.slice(end).replace(/<[^>]+>/g, resolve);
}

try {
  const source = readFileSync(0, 'utf8');
  const figure = render(source, {
    fontFamily, fontFamilyMono: fontFamily, fontSize: 24, padding: 20,
    responsive: false, maxWidth: 960, limit: 12_000, maxEdges: 180,
    outputLimit: 500_000, links: false, images: false,
  });
  if (!(figure.width > 0 && figure.height > 0 && figure.width <= 1440 && figure.height <= 1800)
      || /<(?:image|foreignObject|script)\b|\b(?:xlink:)?href\s*=\s*"(?!#)/i.test(figure.svg)) {
    process.exit(2);
  }
  const svg = standaloneSvg(figure.svg);
  const image = new Resvg(svg, {
    background: '#ffffff',
    font: {
      loadSystemFonts: false, defaultFontFamily: fontFamily,
      fontFiles: [fonts + '/NanumGothic-Regular.ttf', fonts + '/NanumGothic-Bold.ttf'],
    },
  }).render();
  process.stdout.write(image.asPng());
} catch {
  process.exitCode = 2;
}

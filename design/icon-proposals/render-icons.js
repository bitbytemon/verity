const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

const outputDirectory = path.resolve(__dirname, "../../editors/vscode/icons");
const supersampling = 4;
const emerald = [16, 185, 129];
const letterV = [
  [5, 6],
  [23, 6],
  [32, 32],
  [41, 6],
  [59, 6],
  [39, 58],
  [25, 58],
];

function insideRoundedRectangle(x, y, rectangle) {
  const cx = Math.max(rectangle.x + rectangle.radius,
    Math.min(rectangle.x + rectangle.width - rectangle.radius, x));
  const cy = Math.max(rectangle.y + rectangle.radius,
    Math.min(rectangle.y + rectangle.height - rectangle.radius, y));
  return (x - cx) ** 2 + (y - cy) ** 2 <= rectangle.radius ** 2;
}

function insidePolygon(x, y, points) {
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
    const [xi, yi] = points[i];
    const [xj, yj] = points[j];
    const crosses = (yi > y) !== (yj > y) &&
      x < ((xj - xi) * (y - yi)) / (yj - yi) + xi;
    if (crosses) inside = !inside;
  }
  return inside;
}

function crc32(buffer) {
  let crc = 0xffffffff;
  for (const byte of buffer) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit++) {
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const typeBytes = Buffer.from(type, "ascii");
  const checksum = Buffer.concat([typeBytes, data]);
  const output = Buffer.alloc(data.length + 12);
  output.writeUInt32BE(data.length, 0);
  typeBytes.copy(output, 4);
  data.copy(output, 8);
  output.writeUInt32BE(crc32(checksum), data.length + 8);
  return output;
}

function png(size) {
  const rowLength = size * 4 + 1;
  const raw = Buffer.alloc(rowLength * size);

  for (let y = 0; y < size; y++) {
    const rowStart = y * rowLength;
    for (let x = 0; x < size; x++) {
      let red = 0;
      let green = 0;
      let blue = 0;
      let alpha = 0;

      for (let sy = 0; sy < supersampling; sy++) {
        for (let sx = 0; sx < supersampling; sx++) {
          const px = (x + (sx + 0.5) / supersampling) * 64 / size;
          const py = (y + (sy + 0.5) / supersampling) * 64 / size;
          if (insidePolygon(px, py, letterV)) {
            red += emerald[0];
            green += emerald[1];
            blue += emerald[2];
            alpha += 255;
          }
        }
      }

      const samples = supersampling ** 2;
      const covered = alpha / 255;
      const offset = rowStart + 1 + x * 4;
      raw[offset] = covered ? Math.round(red / covered) : 0;
      raw[offset + 1] = covered ? Math.round(green / covered) : 0;
      raw[offset + 2] = covered ? Math.round(blue / covered) : 0;
      raw[offset + 3] = Math.round(alpha / samples);
    }
  }

  const header = Buffer.alloc(13);
  header.writeUInt32BE(size, 0);
  header.writeUInt32BE(size, 4);
  header[8] = 8;
  header[9] = 6;

  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    chunk("IHDR", header),
    chunk("IDAT", zlib.deflateSync(raw)),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

fs.mkdirSync(outputDirectory, { recursive: true });
for (const [size, filename] of [
  [16, "verity-icon-16.png"],
  [32, "verity-icon-32.png"],
  [180, "verity-icon-180.png"],
  [256, "verity-icon.png"],
]) {
  fs.writeFileSync(path.join(outputDirectory, filename), png(size));
  console.log(`Generated ${filename} (${size}x${size})`);
}

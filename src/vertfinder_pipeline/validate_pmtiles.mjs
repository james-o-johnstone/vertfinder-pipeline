import { open } from 'node:fs/promises';
import { PMTiles, TileType } from 'pmtiles';

async function validate(path) {
  const file = await open(path, 'r');
  try {
    const { size } = await file.stat();
    const range = (offset, length) => {
      if (!Number.isSafeInteger(offset) || !Number.isSafeInteger(length)
          || offset < 0 || length < 0 || offset + length > size) {
        throw new Error('Archive range is outside the file');
      }
    };
    const source = {
      getKey: () => path,
      getBytes: async (offset, length) => {
        range(offset, length);
        const data = new Uint8Array(length);
        let read = 0;
        while (read < length) {
          const result = await file.read(data, read, length - read, offset + read);
          if (!result.bytesRead) throw new Error('Truncated archive');
          read += result.bytesRead;
        }
        return { data: data.buffer };
      },
    };
    // The reader requests a 16 KiB initial window even for smaller valid archives.
    const archiveSource = {
      ...source,
      getBytes: (offset, length) => source.getBytes(offset, Math.min(length, size - offset)),
    };
    const archive = new PMTiles(archiveSource);
    const header = await archive.getHeader();
    if (header.specVersion !== 3 || header.tileType !== TileType.Mvt
        || header.minZoom < 10 || header.maxZoom > 16 || header.minZoom > header.maxZoom
        || !header.numAddressedTiles) throw new Error('Invalid archive type/zoom/count');
    const bounds = [header.minLon, header.minLat, header.maxLon, header.maxLat];
    if (!bounds.every(Number.isFinite) || bounds[0] < -180 || bounds[2] > 180
        || bounds[1] < -90 || bounds[3] > 90 || bounds[0] > bounds[2] || bounds[1] > bounds[3]) {
      throw new Error('Invalid archive bounds');
    }
    for (const [offset, length] of [
      [header.rootDirectoryOffset, header.rootDirectoryLength],
      [header.jsonMetadataOffset, header.jsonMetadataLength],
      [header.leafDirectoryOffset, header.leafDirectoryLength],
      [header.tileDataOffset, header.tileDataLength],
    ]) range(offset, length);
    const metadata = await archive.getMetadata();
    if (!metadata.vector_layers?.some(layer => layer.id === 'gradients')) {
      throw new Error('Missing gradients layer');
    }
    const visited = new Set();
    let addressedTiles = 0;
    let entries = 0;
    const walk = async (offset, length, lower, upper, depth = 0) => {
      const key = `${offset}:${length}`;
      if (depth > 4 || visited.has(key)) throw new Error('Cyclic or overdeep directory');
      visited.add(key);
      const directory = await archive.cache.getDirectory(archiveSource, offset, length, header);
      if (!directory.length) throw new Error('Empty directory');
      let previous = -1;
      for (let index = 0; index < directory.length; index++) {
        const entry = directory[index];
        const next = directory[index + 1]?.tileId ?? upper;
        if (!Number.isSafeInteger(entry.tileId) || entry.tileId <= previous
            || entry.tileId < lower || entry.tileId >= upper || next > upper
            || !Number.isSafeInteger(entry.runLength) || entry.runLength < 0
            || !Number.isSafeInteger(entry.offset) || entry.offset < 0
            || !Number.isSafeInteger(entry.length) || entry.length <= 0) {
          throw new Error('Invalid directory entry');
        }
        previous = entry.tileId;
        if (entry.runLength === 0) {
          if (entry.offset + entry.length > header.leafDirectoryLength) throw new Error('Invalid leaf range');
          await walk(header.leafDirectoryOffset + entry.offset, entry.length, entry.tileId, next, depth + 1);
        } else {
          const end = entry.tileId + entry.runLength;
          if (!Number.isSafeInteger(end) || end > next) throw new Error('Overlapping or out-of-range tile run');
          if (entry.offset + entry.length > header.tileDataLength) throw new Error('Invalid tile range');
          range(header.tileDataOffset + entry.offset, entry.length);
          addressedTiles += entry.runLength;
          entries += 1;
        }
      }
    };
    const lower = (4 ** header.minZoom - 1) / 3;
    const upper = (4 ** (header.maxZoom + 1) - 1) / 3;
    await walk(header.rootDirectoryOffset, header.rootDirectoryLength, lower, upper);
    if (addressedTiles !== header.numAddressedTiles || entries !== header.numTileEntries) {
      throw new Error('Directory/header counts disagree');
    }
    return { addressed_tiles: addressedTiles, directories: visited.size, bytes: size, bounds };
  } finally {
    await file.close();
  }
}

try {
  if (process.argv.length !== 3) throw new Error('Usage: node src/vertfinder_pipeline/validate_pmtiles.mjs PATH');
  console.log(JSON.stringify(await validate(process.argv[2])));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}

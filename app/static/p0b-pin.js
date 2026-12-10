// The pin for the question panel: one draggable marker. p0b-ask.js reads its position through pinInvestigation.pin().
const PIN_HINT = '點地圖放置圖釘。';
const toggleButton = document.querySelector('#pin-toggle');
const pinPanel = document.querySelector('#pin-panel');
const pinStatus = document.querySelector('#pin-status');
const pinClear = document.querySelector('#pin-clear');

let pinMap = null;
let pinOn = false;
let pinMarker = null;
let pinLngLat = null;

function placeMarker(lngLat) {
  pinLngLat = lngLat.wrap();
  if (!pinMarker) {
    const element = document.createElement('div');
    element.className = 'investigation-marker';
    element.setAttribute('role', 'img');
    element.setAttribute('aria-label', '落釘調查點');
    pinMarker = new maplibregl.Marker({ element, draggable: true }).setLngLat(pinLngLat).addTo(pinMap);
    pinMarker.on('dragend', () => { pinLngLat = pinMarker.getLngLat().wrap(); });
  } else {
    pinMarker.setLngLat(pinLngLat);
  }
  pinStatus.textContent = '';
}

function removeMarker() {
  pinMarker?.remove();
  pinMarker = null;
  pinLngLat = null;
  pinStatus.textContent = PIN_HINT;
}

function setPinOn(on) {
  pinOn = on;
  toggleButton.setAttribute('aria-pressed', String(on));
  pinPanel.hidden = !on;
  document.body.classList.toggle('pin-on', on);
  pinMap?.getCanvas().style.setProperty('cursor', on ? 'crosshair' : '');
  if (!on || !pinLngLat) removeMarker();
}

window.pinInvestigation = {
  isActive: () => pinOn,
  pin: () => pinLngLat,
  attach(map) {
    pinMap = map;
    map.on('click', (event) => {
      if (pinOn) placeMarker(event.lngLat);
    });
    // Keyboard users cannot click the map: Enter on the focused map drops the pin at its centre.
    map.getCanvas().addEventListener('keydown', (event) => {
      if (pinOn && event.key === 'Enter') placeMarker(map.getCenter());
    });
    toggleButton.disabled = false;
  },
};

toggleButton.addEventListener('click', () => setPinOn(!pinOn));
pinClear.addEventListener('click', removeMarker);

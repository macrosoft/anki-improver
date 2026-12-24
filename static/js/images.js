// Random image card mode: no LLM requests are made on this page.
const MAX_IMAGE_SIZE = 15 * 1024 * 1024;
const IMAGE_FILE_RE = /\.(png|jpe?g|gif|webp|avif|bmp)$/i;

let currentImageCard = null;
let currentImageElement = null;
let pendingImage = null;
let imageReadSequence = 0;

function updateImageButtons() {
    const hasCard = Boolean(currentImageCard && currentImageElement);
    const hasPendingImage = Boolean(pendingImage);
    document.getElementById('btn-copy-image').disabled = !hasCard;
    document.getElementById('btn-save-image').disabled = !hasPendingImage;
    document.getElementById('btn-cancel-image').disabled = !hasPendingImage;
}

function clearImageDropState() {
    const dropArea = document.getElementById('image-drop-area');
    dropArea.classList.remove('drag-over', 'has-replacement');
    if (currentImageElement) {
        currentImageElement.classList.remove('has-replacement');
    }
}

function renderRandomImageCard(card, total) {
    imageReadSequence++;
    currentImageCard = card;
    currentImageElement = null;
    pendingImage = null;

    const preview = document.getElementById('random-card-preview');
    preview.innerHTML = card.preview || '';

    // The server marks the selected image. The fallback keeps the mode usable
    // if an old/an unusual card preview does not contain that marker.
    let targetImage = preview.querySelector('.target-image');
    if (!targetImage) {
        targetImage = document.createElement('img');
        targetImage.className = 'card-image target-image';
        targetImage.src = card.image_url;
        targetImage.alt = 'Изображение карточки';
        preview.appendChild(targetImage);
    }
    targetImage.classList.add('image-drop-target');
    targetImage.title = 'Перетащите сюда файл для замены';
    currentImageElement = targetImage;

    document.getElementById('random-card-meta').textContent = `${card.field} · #${card.id}`;
    document.getElementById('images-stats').textContent =
        `В выбранной колоде найдено карточек с картинками: ${total}.`;
    document.getElementById('random-card').style.display = 'block';
    document.getElementById('image-tools').style.display = 'block';
    document.getElementById('image-file-status').textContent = '';
    document.getElementById('image-file-input').value = '';
    clearImageDropState();
    updateImageButtons();
}

async function loadRandomImageCard() {
    setLoading('btn-random-image', true, '🎲 Случайная карточка', 'Ищем картинку...');
    try {
        const res = await fetch('/api/random_image_card', { cache: 'no-store' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Не удалось выбрать карточку');
        renderRandomImageCard(data.card, data.total);
        hideMessage();
    } catch (err) {
        showMessage('Ошибка: ' + err.message, 'error');
    } finally {
        setLoading('btn-random-image', false, '🎲 Ещё одна случайная карточка', 'Ищем картинку...');
    }
}

function handleImageFile(file) {
    if (!file || !currentImageElement) return;
    if (!IMAGE_FILE_RE.test(file.name) || (file.type && !file.type.startsWith('image/'))) {
        showMessage('Поддерживаются PNG, JPG, GIF, WebP, AVIF и BMP', 'error');
        return;
    }
    if (file.size === 0 || file.size > MAX_IMAGE_SIZE) {
        showMessage('Файл пуст или его размер превышает 15 МБ', 'error');
        return;
    }

    const readId = ++imageReadSequence;
    const reader = new FileReader();
    reader.onload = function() {
        if (readId !== imageReadSequence) return;
        pendingImage = { filename: file.name, data: reader.result };
        currentImageElement.src = reader.result;
        currentImageElement.classList.add('has-replacement');
        document.getElementById('image-drop-area').classList.add('has-replacement');
        document.getElementById('image-file-status').textContent =
            `Новая картинка: ${file.name}. Нажмите «Заменить в Anki», чтобы сохранить.`;
        updateImageButtons();
        hideMessage();
    };
    reader.onerror = function() {
        showMessage('Не удалось прочитать файл изображения', 'error');
    };
    reader.readAsDataURL(file);
}

function cancelImageReplacement() {
    imageReadSequence++;
    pendingImage = null;
    if (currentImageCard && currentImageElement) {
        currentImageElement.src = currentImageCard.image_url;
    }
    document.getElementById('image-file-input').value = '';
    document.getElementById('image-file-status').textContent = '';
    clearImageDropState();
    updateImageButtons();
    hideMessage();
}

async function saveImageReplacement() {
    if (!pendingImage || !currentImageCard) return;

    const button = document.getElementById('btn-save-image');
    button.disabled = true;
    button.innerHTML = '⏳ Сохранение...';
    try {
        const res = await fetch('/api/update_image_card', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                note_id: currentImageCard.id,
                field: currentImageCard.field,
                old_src: currentImageCard.image_src,
                filename: pendingImage.filename,
                data: pendingImage.data
            })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Не удалось сохранить картинку');

        currentImageCard.image_src = data.filename;
        currentImageCard.image_url = data.image_url;
        currentImageCard.preview = data.preview;
        currentImageElement.src = data.image_url;
        pendingImage = null;
        imageReadSequence++;
        document.getElementById('image-file-input').value = '';
        document.getElementById('image-file-status').textContent =
            'Замена сохранена в Anki. Можно скопировать новую картинку или выбрать другую.';
        clearImageDropState();
        updateImageButtons();
        showMessage('Картинка успешно заменена в Anki!', 'success');
    } catch (err) {
        showMessage('Ошибка сохранения: ' + err.message, 'error');
    } finally {
        button.innerHTML = '✓ Заменить в Anki';
        updateImageButtons();
    }
}

function canvasToPng(canvas) {
    return new Promise((resolve, reject) => {
        canvas.toBlob(blob => {
            if (blob) resolve(blob);
            else reject(new Error('Браузер не смог подготовить PNG'));
        }, 'image/png');
    });
}

function drawImageToPng(source, width, height) {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext('2d');
    context.drawImage(source, 0, 0, width, height);
    return canvasToPng(canvas);
}

async function imageBlobToPng(blob) {
    if (blob.type === 'image/png') return blob;

    if (window.createImageBitmap) {
        try {
            const bitmap = await createImageBitmap(blob);
            try {
                return await drawImageToPng(bitmap, bitmap.width, bitmap.height);
            } finally {
                if (bitmap.close) bitmap.close();
            }
        } catch (err) {
            // Fall through to an <img> decoder for browsers with partial support.
        }
    }

    const url = URL.createObjectURL(blob);
    try {
        const image = new Image();
        image.src = url;
        await new Promise((resolve, reject) => {
            image.onload = resolve;
            image.onerror = () => reject(new Error('Не удалось декодировать изображение'));
        });
        return await drawImageToPng(image, image.naturalWidth, image.naturalHeight);
    } finally {
        URL.revokeObjectURL(url);
    }
}

async function copyCurrentImage() {
    if (!currentImageElement) return;
    const button = document.getElementById('btn-copy-image');
    button.disabled = true;
    button.innerHTML = '⏳ Копирование...';
    try {
        if (!navigator.clipboard || !navigator.clipboard.write || !window.ClipboardItem) {
            throw new Error('браузер не поддерживает копирование изображений');
        }
        const source = currentImageElement.getAttribute('src') || currentImageElement.src;
        const response = await fetch(source, { cache: 'no-store' });
        if (!response.ok) throw new Error('не удалось прочитать картинку');
        const blob = await response.blob();
        if (!blob.type.startsWith('image/')) throw new Error('Это не изображение');
        const pngBlob = await imageBlobToPng(blob);
        await navigator.clipboard.write([
            new window.ClipboardItem({ 'image/png': pngBlob })
        ]);
        showMessage('Картинка скопирована в буфер обмена!', 'success');
    } catch (err) {
        showMessage('Не удалось скопировать картинку: ' + err.message, 'error');
    } finally {
        button.innerHTML = '📋 Копировать картинку';
        updateImageButtons();
    }
}

// Drag & drop is attached to the whole preview, while the target image stays
// visibly highlighted so it is clear which image will be replaced.
const imageDropArea = document.getElementById('image-drop-area');
['dragenter', 'dragover'].forEach(eventName => {
    imageDropArea.addEventListener(eventName, event => {
        if (!currentImageCard) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'copy';
        imageDropArea.classList.add('drag-over');
    });
});
imageDropArea.addEventListener('dragleave', event => {
    if (!imageDropArea.contains(event.relatedTarget)) {
        imageDropArea.classList.remove('drag-over');
    }
});
imageDropArea.addEventListener('drop', event => {
    event.preventDefault();
    imageDropArea.classList.remove('drag-over');
    if (!currentImageCard) return;
    const file = event.dataTransfer.files && event.dataTransfer.files[0];
    if (file) {
        handleImageFile(file);
    } else {
        showMessage('Перетащите файл изображения, а не ссылку или текст', 'error');
    }
});

document.getElementById('image-file-input').addEventListener('change', event => {
    handleImageFile(event.target.files[0]);
    event.target.value = '';
});

updateImageButtons();

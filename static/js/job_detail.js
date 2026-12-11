// Tela da vaga (/vagas/<id>/). Extraido de templates/core/job_detail.html em R-27.
//
// Sem o Gemini, saíram daqui a importação de PDF, a busca no banco com análise e a
// geração de parecer: quem busca, avalia e escreve o parecer agora é a LLM da
// recrutadora, pelo conector MCP. A tela muda etapa, status e busca booleana e mostra o
// parecer gravado.

// Função para obter CSRF token
function getCookie(name) {
  let cookieValue = null;
  if (document.cookie && document.cookie !== '') {
    const cookies = document.cookie.split(';');
    for (let i = 0; i < cookies.length; i++) {
      const cookie = cookies[i].trim();
      if (cookie.substring(0, name.length + 1) === (name + '=')) {
        cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
        break;
      }
    }
  }
  return cookieValue;
}


const generateBooleanBtn = document.getElementById('generateBooleanBtn');
if (generateBooleanBtn) {
  const booleanTextEl = document.getElementById('booleanSearchText');
  const booleanStatusEl = document.getElementById('booleanSearchStatus');
  generateBooleanBtn.addEventListener('click', async () => {
    const url = generateBooleanBtn.getAttribute('data-url');
    generateBooleanBtn.disabled = true;
    generateBooleanBtn.textContent = 'Criando...';
    if (booleanStatusEl) {
      booleanStatusEl.textContent = 'Gerando busca booleana...';
    }
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: {
          'X-CSRFToken': getCookie('csrftoken'),
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({}),
      });
      const data = await resp.json();
      if (!resp.ok || data.error) {
        throw new Error(data.error || 'Erro ao gerar busca booleana.');
      }
      if (booleanTextEl) {
        booleanTextEl.textContent = data.boolean_search || 'Nenhuma busca definida.';
      }
      if (booleanStatusEl) {
        booleanStatusEl.textContent = 'Busca booleana atualizada.';
      }
    } catch (err) {
      if (booleanStatusEl) {
        booleanStatusEl.textContent = err.message || 'Falha ao gerar busca booleana.';
      }
    } finally {
      generateBooleanBtn.disabled = false;
      generateBooleanBtn.textContent = 'Criar busca';
    }
  });
}

// Tenta obter CSRF token do cookie ou do input hidden
function getCSRFToken() {
  let token = getCookie('csrftoken');
  if (!token) {
    const csrfInput = document.querySelector('[name=csrfmiddlewaretoken]');
    if (csrfInput) {
      token = csrfInput.value;
    }
  }
  return token;
}

// Atualização de status do candidato
document.querySelectorAll('.status-select').forEach(select => {
  select.addEventListener('change', async function() {
    const candidateJobId = this.getAttribute('data-candidate-job-id');
    const jobId = this.getAttribute('data-job-id');
    const newStatus = this.value;
    const originalValue = this.getAttribute('data-original-value') || '';
    
    // Desabilita o select durante a requisição
    this.disabled = true;
    this.style.opacity = '0.6';
    
    try {
      const formData = new FormData();
      formData.append('pipeline_status', newStatus);
      const csrftoken = getCSRFToken();
      
      if (!csrftoken) {
        throw new Error('Token CSRF não encontrado. Recarregue a página.');
      }
      
      formData.append('csrfmiddlewaretoken', csrftoken);
      
      const response = await fetch(`/vagas/${jobId}/candidatos/${candidateJobId}/status/`, {
        method: 'POST',
        body: formData,
        headers: {
          'X-CSRFToken': csrftoken
        },
        credentials: 'same-origin'
      });
      
      const responseData = await response.json().catch(() => ({}));
      
      if (!response.ok) {
        throw new Error(responseData.error || `Erro ${response.status}: ${response.statusText}`);
      }
      
      // Atualiza o valor original para o novo status
      this.setAttribute('data-original-value', newStatus);
      
      // Se o status for CANDIDATO_PRONTO e houver ready_at, atualiza a coluna
      if (responseData.ready_at) {
        const row = this.closest('tr');
        const readyAtCell = row.querySelector('.ready-at-cell');
        if (readyAtCell) {
          readyAtCell.textContent = responseData.ready_at;
        }
      }

      // Feedback visual de sucesso
      this.style.borderColor = 'var(--primary)';
      setTimeout(() => {
        this.style.borderColor = 'var(--border)';
      }, 1000);
      
    } catch (error) {
      console.error('Erro ao atualizar status:', error);
      // Reverte para o valor original
      this.value = originalValue;
      alert('Erro ao atualizar status: ' + error.message);
    } finally {
      this.disabled = false;
      this.style.opacity = '1';
    }
  });
  
  // Salva o valor original ao carregar
  select.setAttribute('data-original-value', select.value);
});

// Atualização de status da vaga
document.querySelectorAll('.job-status-select').forEach(select => {
  select.addEventListener('change', async function() {
    const jobId = this.getAttribute('data-job-id');
    const newStatus = this.value;
    const originalValue = this.getAttribute('data-original-value') || '';
    
    // Desabilita o select durante a requisição
    this.disabled = true;
    this.style.opacity = '0.6';
    
    try {
      const formData = new FormData();
      formData.append('status', newStatus);
      const csrftoken = getCSRFToken();
      
      if (!csrftoken) {
        throw new Error('Token CSRF não encontrado. Recarregue a página.');
      }
      
      formData.append('csrfmiddlewaretoken', csrftoken);
      
      const response = await fetch(`/vagas/${jobId}/status/`, {
        method: 'POST',
        body: formData,
        headers: {
          'X-CSRFToken': csrftoken
        },
        credentials: 'same-origin'
      });
      
      const responseData = await response.json().catch(() => ({}));
      
      if (!response.ok) {
        throw new Error(responseData.error || `Erro ${response.status}: ${response.statusText}`);
      }
      
      // Atualiza o valor original para o novo status
      this.setAttribute('data-original-value', newStatus);
      
      // Feedback visual de sucesso
      this.style.borderColor = 'var(--primary)';
      setTimeout(() => {
        this.style.borderColor = 'var(--border)';
      }, 1000);
      
    } catch (error) {
      console.error('Erro ao atualizar status da vaga:', error);
      // Reverte para o valor original
      this.value = originalValue;
      alert('Erro ao atualizar status da vaga: ' + error.message);
    } finally {
      this.disabled = false;
      this.style.opacity = '1';
    }
  });
  select.setAttribute('data-original-value', select.value);
});

// Modal de parecer: só mostra o texto gravado. O texto vem do <div hidden> da própria
// linha e entra por textContent — é escrito pela LLM, nunca vira HTML.
const parecerModalOverlay = document.getElementById('parecerModalOverlay');
const parecerCandidateName = document.getElementById('parecerCandidateName');
const parecerTipo = document.getElementById('parecerTipo');
const parecerText = document.getElementById('parecerText');
const parecerCopiarBtn = document.getElementById('parecerCopiarBtn');
const parecerFecharBtn = document.getElementById('parecerFecharBtn');

function fecharParecer() {
  parecerModalOverlay.classList.remove('active');
}

if (parecerModalOverlay) {
  document.querySelectorAll('.btn-parecer').forEach(btn => {
    btn.addEventListener('click', function() {
      const fonte = this.parentElement.querySelector('.parecer-fonte');
      parecerCandidateName.textContent = this.getAttribute('data-candidate-name') || 'Candidato';
      parecerTipo.textContent = this.getAttribute('data-parecer-type') || '';
      parecerText.textContent = fonte ? fonte.textContent.trim() : '';
      parecerCopiarBtn.textContent = 'Copiar';
      parecerModalOverlay.classList.add('active');
    });
  });
  parecerCopiarBtn.addEventListener('click', function() {
    navigator.clipboard.writeText(parecerText.textContent).then(() => {
      parecerCopiarBtn.textContent = 'Copiado';
    });
  });
  parecerFecharBtn.addEventListener('click', fecharParecer);
  parecerModalOverlay.addEventListener('click', function(e) {
    if (e.target === parecerModalOverlay) fecharParecer();
  });
}

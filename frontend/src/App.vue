<template>
  <div class="app-container">
    <!-- 桌面端自定义标题栏 -->
    <header class="titlebar">
      <div class="drag-region"></div>
      <div class="brand">
        <span class="brand-text">Human Emotion Companion</span>
      </div>
      <div class="window-controls">
        <button class="win-btn" @click="minimize" title="最小化">
          <Minus size="14" />
        </button>
        <button class="win-btn" @click="maximize" title="最大化">
          <Square size="12" />
        </button>
        <button class="win-btn danger" @click="close" title="关闭">
          <X size="16" />
        </button>
      </div>
    </header>

    <div class="main-layout">
      <!-- 左侧导航栏 -->
      <nav class="sidebar">
        <div class="nav-links">
          <router-link to="/chat" class="nav-item" active-class="active">
            <MessageSquare size="20" />
            <span>陪伴</span>
          </router-link>
          <router-link to="/call" class="nav-item" active-class="active">
            <Phone size="20" />
            <span>通话</span>
          </router-link>
          <router-link to="/memory" class="nav-item" active-class="active">
            <Brain size="20" />
            <span>记忆</span>
          </router-link>
        </div>
        <div class="nav-bottom">
          <router-link to="/settings" class="nav-item" active-class="active">
            <Settings size="20" />
            <span>设置</span>
          </router-link>
        </div>
      </nav>

      <!-- 右侧内容区 -->
      <main class="content-area">
        <router-view v-slot="{ Component }">
          <transition name="fade" mode="out-in">
            <component :is="Component" />
          </transition>
        </router-view>
      </main>
    </div>
  </div>
</template>

<script setup>
import { Minus, Square, X, MessageSquare, Phone, Brain, Settings } from 'lucide-vue-next'

// 桌面端窗口控制，调用 Electron 注入的 preload api
const api = window.desktop || null

const minimize = () => {
  if (api) api.minimize()
}
const maximize = () => {
  if (api) api.maximize()
}
const close = () => {
  if (api) api.close()
}
</script>

<style lang="scss" scoped>
.app-container {
  display: flex;
  flex-direction: column;
  height: 100vh;
  width: 100vw;
  background-color: var(--bg-app);
}

.titlebar {
  display: flex;
  align-items: center;
  height: var(--titlebar-height);
  background: var(--bg-sidebar);
  position: relative;
  z-index: 1000;
  
  .drag-region {
    position: absolute;
    top: 0;
    left: 0;
    right: 120px; /* 留出右侧按钮区不可拖拽 */
    bottom: 0;
    -webkit-app-region: drag;
  }

  .brand {
    padding-left: 24px;
    display: flex;
    align-items: center;
    pointer-events: none;
    
    .brand-text {
      font-size: 13px;
      font-weight: 500;
      color: var(--text-primary);
      letter-spacing: 0.05em;
    }
  }

  .window-controls {
    margin-left: auto;
    display: flex;
    height: 100%;
    -webkit-app-region: no-drag;

    .win-btn {
      width: 46px;
      height: 100%;
      border: none;
      background: transparent;
      color: var(--text-secondary);
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: all 0.2s ease;

      &:hover {
        background: rgba(0, 0, 0, 0.05);
        color: var(--text-primary);
      }

      &.danger:hover {
        background: var(--danger-color);
        color: white;
      }
    }
  }
}

.main-layout {
  display: flex;
  flex: 1;
  overflow: hidden;
}

.sidebar {
  width: 80px;
  background-color: var(--bg-sidebar);
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 24px 0;
  border-right: 1px solid var(--border-light);

  .nav-links, .nav-bottom {
    display: flex;
    flex-direction: column;
    gap: 16px;
    width: 100%;
    align-items: center;
  }

  .nav-bottom {
    margin-top: auto;
  }

  .nav-item {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    width: 56px;
    height: 56px;
    border-radius: var(--radius-md);
    color: var(--text-secondary);
    text-decoration: none;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    gap: 4px;

    span {
      font-size: 10px;
      font-weight: 500;
      opacity: 0;
      transform: translateY(4px);
      transition: all 0.3s ease;
      position: absolute;
      bottom: 6px;
    }

    svg {
      transition: all 0.3s ease;
    }

    &:hover {
      color: var(--text-primary);
      background: rgba(0, 0, 0, 0.03);
    }

    &.active {
      background: var(--bg-card);
      color: var(--accent-color);
      box-shadow: var(--shadow-sm);
      
      svg {
        transform: translateY(-6px);
      }
      
      span {
        opacity: 1;
        transform: translateY(0);
      }
    }
  }
}

.content-area {
  flex: 1;
  position: relative;
  overflow: hidden;
  padding: 24px;
  background: var(--bg-app);
}

/* 路由切换动画 */
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.3s ease, transform 0.3s ease;
}
.fade-enter-from {
  opacity: 0;
  transform: translateY(10px);
}
.fade-leave-to {
  opacity: 0;
  transform: translateY(-10px);
}
</style>

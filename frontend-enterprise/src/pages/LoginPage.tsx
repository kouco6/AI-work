import { useState, type KeyboardEvent } from 'react';
import { ArrowRight, Eye, EyeOff, Lock, LogIn, User } from 'lucide-react';

import { api, TENANT_ID } from '../api/client';
import { setEnterpriseAuthSession, type EnterpriseAuthSession } from '../auth';
import BrandLogo from '../components/BrandLogo';
import officeHero from '../assets/itc-office-hero.png';

export type LoginPageProps = {
  onLogin: (session: EnterpriseAuthSession) => void;
};

/**
 * 登录页（itc 品牌化）——按新 UI 设计（效果图 01）重做：
 * 左侧品牌 + 3D 数字办公室主视觉，右侧卡片式「账号登录」。
 */
export default function LoginPage({ onLogin }: LoginPageProps) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [usernameError, setUsernameError] = useState('');
  const [passwordError, setPasswordError] = useState('');
  const [loading, setLoading] = useState(false);

  async function login() {
    const trimmedUsername = username.trim();
    const trimmedPassword = password.trim();
    setUsernameError(trimmedUsername ? '' : '请输入账号');
    setPasswordError(trimmedPassword ? '' : '请输入密码');
    if (!trimmedUsername || !trimmedPassword) return;

    setLoading(true);
    try {
      const session = await api.post<EnterpriseAuthSession>('/api/auth/login', {
        tenant_id: TENANT_ID,
        username: trimmedUsername,
        password: trimmedPassword,
      });
      setEnterpriseAuthSession(session);
      onLogin(session);
    } catch (error) {
      const messageText = error instanceof Error ? error.message : '登录失败';
      setUsernameError('账号输入错误');
      setPasswordError(messageText || '密码输入错误');
    } finally {
      setLoading(false);
    }
  }

  function onFieldKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Enter') void login();
  }

  const fieldClass = (error: string, filled: boolean) =>
    `flex h-[46px] w-full items-center gap-[10px] rounded-[10px] border bg-white px-[14px] transition-colors ${
      error ? 'border-[#f54a45]' : filled ? 'border-[#1a71ff]' : 'border-[#e3e7f1] focus-within:border-[#1a71ff]'
    }`;

  return (
    <div className="relative min-h-screen bg-[linear-gradient(135deg,#eaf1fb_0%,#f5f8fd_45%,#eef3fb_100%)]">
      <div className="mx-auto flex min-h-screen max-w-[1600px] flex-col px-[32px] py-[24px] lg:grid lg:grid-cols-[1.25fr_minmax(380px,440px)] lg:items-center lg:gap-[40px]">
        {/* 左：品牌 + 3D 数字办公室主视觉 */}
        <div className="relative flex flex-col">
          <div className="pt-[8px]">
            <BrandLogo markSize={30} />
          </div>
          <h1 className="mt-[40px] text-[40px] font-bold leading-[1.15] tracking-tight text-[#122a4d] lg:mt-[56px] lg:text-[52px]">
            <span className="text-[#1a71ff]">AI</span>数字员工平台
          </h1>
          <p className="mt-[16px] max-w-[560px] text-[15px] leading-[24px] text-[#5b6b85]">
            调度数字员工与知识，让任务在同一个工作台协同推进。
          </p>
          <img
            src={officeHero}
            alt="数字办公室"
            className="mt-[24px] w-full max-w-[760px] select-none object-contain"
            draggable={false}
          />
        </div>

        {/* 右：登录卡 */}
        <div className="flex items-center justify-center lg:justify-end">
          <div className="w-full max-w-[440px] rounded-[24px] border-[0.5px] border-[#e3e7f1] bg-white p-[32px] shadow-[0_24px_60px_-24px_rgba(26,113,255,0.25)] lg:p-[40px]">
            <div className="flex size-[46px] items-center justify-center rounded-[14px] bg-[#eaf1ff]">
              <LogIn className="size-[22px] text-[#1a71ff]" />
            </div>
            <h2 className="mt-[18px] text-[26px] font-semibold text-[#122a4d]">账号登录</h2>

            <form
              className="mt-[24px] flex flex-col"
              onSubmit={(event) => {
                event.preventDefault();
                void login();
              }}
            >
              <label className="text-[13px] text-[#464c5e]">企业账号</label>
              <div className={`mt-[8px] ${fieldClass(usernameError, Boolean(username))}`}>
                <User className="size-[18px] shrink-0 text-[#9aa7bd]" />
                <input
                  value={username}
                  autoComplete="username"
                  placeholder="请输入企业账号"
                  aria-label="账号"
                  onChange={(event) => {
                    setUsername(event.target.value);
                    if (usernameError) setUsernameError('');
                  }}
                  onKeyDown={onFieldKeyDown}
                  className="min-w-0 flex-1 border-0 bg-transparent text-[14px] text-[#18181a] outline-none placeholder:text-[#9aa7bd]"
                />
              </div>
              {usernameError && <span className="mt-[6px] text-[12px] text-[#f54a45]">{usernameError}</span>}

              <label className="mt-[20px] text-[13px] text-[#464c5e]">密码</label>
              <div className={`mt-[8px] ${fieldClass(passwordError, Boolean(password))}`}>
                <Lock className="size-[18px] shrink-0 text-[#9aa7bd]" />
                <input
                  value={password}
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  placeholder="请输入密码"
                  aria-label="密码"
                  onChange={(event) => {
                    setPassword(event.target.value);
                    if (passwordError) setPasswordError('');
                  }}
                  onKeyDown={onFieldKeyDown}
                  className="min-w-0 flex-1 border-0 bg-transparent text-[14px] text-[#18181a] outline-none placeholder:text-[#9aa7bd]"
                />
                <button
                  type="button"
                  aria-label={showPassword ? '隐藏密码' : '显示密码'}
                  onClick={() => setShowPassword((prev) => !prev)}
                  className="grid shrink-0 place-items-center text-[#9aa7bd] outline-none transition-colors hover:text-[#464c5e]"
                >
                  {showPassword ? <EyeOff className="size-[18px]" /> : <Eye className="size-[18px]" />}
                </button>
              </div>
              {passwordError && <span className="mt-[6px] text-[12px] text-[#f54a45]">{passwordError}</span>}

              <button
                type="submit"
                disabled={loading}
                className="mt-[28px] flex h-[48px] w-full items-center justify-center gap-[8px] rounded-[10px] bg-[#1a71ff] text-[15px] font-medium text-white transition-colors hover:bg-[#0f63f0] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {loading ? '登录中…' : '登录工作台'}
                {!loading && <ArrowRight className="size-[18px]" />}
              </button>
            </form>
          </div>
        </div>
      </div>
    </div>
  );
}

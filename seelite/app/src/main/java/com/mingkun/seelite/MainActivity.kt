package com.mingkun.seelite

import android.app.Activity
import android.os.Bundle
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient

/**
 * see Lite：只含「休息」「米家」两页的轻量壳。
 * 直接加载网页版 lite 模式（?lite=1），页面更新随服务端，无需发版。
 * 首次打开用 see 口令登录一次，会话存 WebView localStorage。
 */
class MainActivity : Activity() {
    private lateinit var web: WebView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        web = WebView(this)
        setContentView(web)
        web.settings.javaScriptEnabled = true
        web.settings.domStorageEnabled = true
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val u = request.url.toString()
                // http(s) 的页面内跳转留在 WebView；其余 scheme（tel:/intent: 等）交给系统
                return !(u.startsWith("http://") || u.startsWith("https://"))
            }
        }
        if (savedInstanceState != null) web.restoreState(savedInstanceState)
        else web.loadUrl("https://5130599.best/see/?lite=1")
    }

    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else super.onBackPressed()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }
}

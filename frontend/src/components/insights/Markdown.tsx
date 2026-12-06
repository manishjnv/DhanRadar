import ReactMarkdown from 'react-markdown';

/** Article markdown. `## ` headings never reach it (the parser splits on them). */
export function Markdown({ text }: { text: string }) {
  return (
    <div className="space-y-4 text-body text-ink">
      <ReactMarkdown
        components={{
          h1: ({ children }) => <h3 className="text-h3 font-medium text-ink mt-4 mb-1">{children}</h3>,
          h2: ({ children }) => <h3 className="text-h3 font-medium text-ink mt-4 mb-1">{children}</h3>,
          h3: ({ children }) => <h3 className="text-h3 font-medium text-ink mt-4 mb-1">{children}</h3>,
          p: ({ children }) => <p className="text-body text-ink leading-relaxed">{children}</p>,
          ul: ({ children }) => (
            <ul className="list-disc list-outside pl-5 space-y-1 text-body text-ink">{children}</ul>
          ),
          ol: ({ children }) => (
            <ol className="list-decimal list-outside pl-5 space-y-1 text-body text-ink">{children}</ol>
          ),
          li: ({ children }) => <li className="text-body text-ink">{children}</li>,
          strong: ({ children }) => <strong className="font-semibold text-ink">{children}</strong>,
          em: ({ children }) => <em className="italic text-ink-secondary">{children}</em>,
          blockquote: ({ children }) => (
            <blockquote className="border-l-4 border-line pl-4 text-ink-secondary italic">{children}</blockquote>
          ),
          code: ({ children }) => (
            <code className="font-mono text-small bg-surface-2 px-1 py-0.5 rounded-sm text-ink">{children}</code>
          ),
          a: ({ href, children }) => {
            const external = href?.startsWith('http');
            return (
              <a
                href={href}
                className="text-royal underline underline-offset-2 hover:text-royal/80"
                target={external ? '_blank' : undefined}
                rel={external ? 'noopener noreferrer' : undefined}
              >
                {children}
              </a>
            );
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
